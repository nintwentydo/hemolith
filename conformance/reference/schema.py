"""What a database declares: tables, fields, references, ends and rules."""
import itertools
from dataclasses import dataclass, field, replace

from .errors import Refused
from .text import no_type
from .values import MOST_LENGTH, MOST_PLACES, SIMPLE, SORTABLE, Type, decimal, read_int


@dataclass(frozen=True)
class Field:
    name: str
    type: Type
    optional: bool = False
    default: object = None      # a value, or NOW
    on_delete: str = "restrict"
    enum: str | None = None     # the name of its enum type, if it uses one
    back: str | None = None     # the name of its way back, if it has one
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


class Rule(tuple):
    """The fields of a unique rule, or a check's condition and its text. `made` goes up with each new rule, and stays when a field
    is renamed. It tells two rules that say the same thing apart, because a list of changes can have both for a while."""
    count = itertools.count()

    def __new__(cls, parts, made=None):
        rule = super().__new__(cls, parts)
        rule.made = next(cls.count) if made is None else made
        return rule


@dataclass
class Table:
    name: str
    fields: dict = field(default_factory=dict)
    ways: dict = field(default_factory=dict)        # each way back that leads here. It's worked out once a list of changes ends.
    uniques: list = field(default_factory=list)     # field names
    checks: list = field(default_factory=list)      # (condition, its text). The condition is only read once a list of changes ends.
    ends: Ends | None = None
    back: str | None = None     # the name of the way back that a pair of ends has
    indexes: list = field(default_factory=list)     # (name or None, field names, the ones that are desc)
    searched: list = field(default_factory=list)    # (name or None, the text field), for each text index
    rule_names: dict = field(default_factory=dict)  # a rule's name to when it was made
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
                               ways=dict(t.ways), indexes=list(t.indexes), searched=list(t.searched)) for t in self.tables.values()), self.types)

    def references(self):
        """Every reference in the database, as (table, field)."""
        return [(t, f) for t in self.tables.values() for f in t.fields.values() if f.type.name == "row"]


class Declarer:
    """Adds the tables one request makes. A reference can name a table made later in the same
    request, because two tables that point at each other couldn't be made any other way."""

    def __init__(self, schema, checker):
        self.schema, self.checker = schema, checker
        self.waiting = {}       # each name that a reference waits for until a table is made with it, to its first place in the text
        self.places = {}        # what might turn out not to be allowed, to its place in the text

    def declare(self, new):
        self.free_name(new.table, new.table_at, new_table=True)
        table = Table(new.table)
        for f in new.fields:
            if f.name == "id":
                raise Refused("duplicate_name", "Every row already has a field called 'id'.", f.at)
            if f.name in table.fields:
                raise Refused("duplicate_name", f"{table.name} has two fields called {f.name!r}.", f.at)
            table.fields[f.name] = self.field(f)
        self.schema.tables[table.name] = table
        self.waiting.pop(table.name, None)
        for ends in new.ends:
            self.name_ends(table, ends, ends.at)
        for f in new.fields:
            if f.unique:
                self.unique(table, (f.name,), f.at)
        for names, at in new.uniques:
            self.unique(table, names, at)
        for value, _ in [c for f in new.fields for c in f.checks] + list(new.checks):
            self.checker.changer.new_check(table, value)
        for f in new.fields:
            if f.default:
                default = self.checker.starting_value(f, table.fields[f.name])
                table.fields[f.name] = replace(table.fields[f.name], default=default)
        for name, at in new.named:
            self.name_by(table, name, at)
        return table

    def field(self, new):
        """A new field, without its default. Whether the structure allows it is only asked once the list ends."""
        f = Field(new.name, self.type(new), new.optional, None, new.on_delete or "restrict", self.enum_name(new), new.inverse)
        self.places |= {("on delete", f.made): new.on_delete_at, ("inverse", f.made): new.inverse_at}
        return f

    def free_name(self, name, at, new_table=False):
        """Tables and enum types share their names, so one word never means two things. If a reference waits for one, only a new table
        can have it."""
        for what, there in (("a table", self.schema.tables), ("an enum type", self.schema.types)):
            if name in there:
                raise Refused("duplicate_name", f"There's already {what} called {name!r}.", at)
        if name in self.waiting and not new_table:
            raise Refused("duplicate_name", f"A reference in this request is waiting for a new table called {name!r}. Make that table, or pick another name.", at)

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
        """An index only makes a query quicker, so nothing here reads one. It still has to make sense.
        A text index is what lets a field be searched."""
        table = self.checker.table(new.table, new.table_at)
        if new.text:
            self.text_field(table, new.fields[0], new.table_at)
        else:
            self.rule_fields(table, new.fields, new.table_at, "An index")
        self.places["index", table.made] = new.table_at
        others = [i for t in self.schema.tables.values() for i in (*t.indexes, *t.searched)]
        if new.name and any(name == new.name for name, *_ in others):
            raise Refused("duplicate_name", f"There's already an index called {new.name!r}.", new.name_at)
        if new.text:
            table.searched.append((new.name, new.fields[0]))
        else:
            table.indexes.append((new.name, new.fields, new.down))
        return table

    def text_field(self, table, name, at):
        if name != "id" and name not in table.fields:
            raise self.checker.no_field(table.name, name, table.fields, at)
        if name == "id" or table.fields[name].type.name != "text":
            raise Refused("bad_rule", f"A text index needs a text field, and {name!r} isn't one.", at)

    def enum_name(self, f):
        return f.details[0][0] if f.type == "named" else None

    def type(self, f, waits=True):
        """`waits` says whether a reference can name a table that isn't there yet. Only a new field's can."""
        if f.type in SIMPLE:
            return SIMPLE[f.type]
        if f.type == "decimal":
            digits, at = f.details
            places = read_int(digits)
            if places is None or places > MOST_PLACES:
                raise Refused("bad_rule", f"A decimal can have 0 to {MOST_PLACES} places.", at)
            return decimal(places)
        if f.type == "vector":
            digits, at, measure = f.details
            length = read_int(digits)
            if length is None or not 1 <= length <= MOST_LENGTH:
                raise Refused("bad_rule", f"A vector can have 1 to {MOST_LENGTH:,} numbers.", at)
            return Type("vector", length=length, measure=measure)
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
                if name in self.schema.types or not waits:
                    raise self.checker.no_table(name, at)
                self.waiting.setdefault(name, at)
        return Type("row", tables=tuple(names))

    def finish(self):
        """A table that a reference waited for, and that nobody made, is a mistake. That's so even if the reference has gone again."""
        for target, at in self.waiting.items():
            raise self.checker.no_table(target, at)

    def name_ends(self, table, new, at):
        if table.ends:
            raise Refused("bad_ends", f"{table.name} already names its ends. A table has one pair.", at)
        for name in (new.a, new.b):
            if name not in table.fields:
                raise self.checker.no_field(table.name, name, table.fields, at)
        if new.a == new.b:
            raise Refused("bad_ends", "The two ends need to be different fields.", at)
        table.ends, table.back = Ends(new.a, new.b, new.both_ways), new.inverse
        self.places |= {("ends", table.made): at, ("pair", table.made): new.inverse_at}

    def rule_fields(self, table, names, at, what):
        for name in names:
            if name == "id":
                raise Refused("bad_rule", f"{what} can't use 'id'. No two rows have the same one, and it's always quick "
                              "to find.", at)
            if name not in table.fields:
                raise self.checker.no_field(table.name, name, table.fields, at)
        if len(set(names)) < len(names):
            raise Refused("bad_rule", f"{what} names the same field twice.", at)

    def unique(self, table, names, at):
        self.rule_fields(table, names, at, "A unique rule")
        table.uniques.append(Rule(names))
        self.places["unique", table.uniques[-1].made] = at

    # What has to be right once a list of changes ends

    def allowed(self, new):
        """Refuses a structure that no database could have, whatever is in its rows. `new` has the tables this list made."""
        for table in self.schema.tables.values():
            for f in table.fields.values():
                if f.on_delete == "set null" and not f.optional:
                    raise Refused("bad_field_option", f"{table.name}.{f.name} is required, so a delete can't clear it. Mark it optional.",
                                  self.places.get(("on delete", f.made)))
            self.ends(table, self.places.get(("ends", table.made)))
            self.rules(table, table.name in new)
        for table in self.schema.tables.values():
            table.ways = {}
            for name, way, at in self.ways_to(table):
                if name == "id" or name in table.fields or name in table.ways:
                    raise Refused("duplicate_name", f"{table.name} already has something called {name!r}. Pick another name after "
                                  "inverse.", at)
                table.ways[name] = way

    def ways_to(self, table):
        """The name of each way back that leads to a table, where it comes from, and its place in the text."""
        ways = [(f.back, Way(other.name, f.name), self.places.get(("inverse", f.made))) for other, f in self.schema.references()
                if f.back and table.name in f.type.tables]
        return ways + [(other.back, Way(other.name, None), self.places.get(("pair", other.made))) for other in self.schema.tables.values()
                       if other.back and table.name in other.fields[other.ends.a].type.tables]

    def ends(self, table, at):
        ends = table.ends
        if not ends:
            return
        for name in (ends.a, ends.b):
            f = table.fields[name]
            if f.type.name != "row" or f.optional or len(f.type.tables) != 1:
                raise Refused("bad_ends", f"{table.name}.{name} can't be an end. An end is a required reference to one table.", at)
            if ends.both_ways and f.back:
                raise Refused("end_inverse", f"{table.name} goes both ways, so a way back from {name!r} would miss the links saved the "
                              f"other way round. Name the pair instead: between {ends.a} and {ends.b} inverse {f.back}.",
                              self.places.get(("inverse", f.made), at))
        a, b = table.fields[ends.a].type, table.fields[ends.b].type
        if ends.both_ways and a != b:
            raise Refused("bad_ends", f"A link that goes both ways joins two rows of one table. {ends.a!r} is a {a} and {ends.b!r} is a {b}.", at)

    def rules(self, table, new):
        ends, found = table.ends, []
        for names in table.uniques:
            at = self.places.get(("unique", names.made))
            self.can_compare(table, names, "A unique rule", at)
            if ends and ends.both_ways and len({ends.a, ends.b} & set(names)) == 1:
                why = f"{table.name} goes both ways, so a unique rule needs both {ends.a!r} and {ends.b!r}, or neither."
                raise Refused("bad_rule", why, at) if new else Refused("one_end_unique", why, at)
            if any(set(names) == set(other) for other in found):
                raise Refused("bad_rule", f"{table.name} has unique ({', '.join(names)}) twice.", at)
            found.append(names)
        found, at = [], self.places.get(("index", table.made))
        for _, *index in table.indexes:
            self.can_compare(table, index[0], "An index", at)
            if index in found:
                raise Refused("bad_rule", f"{table.name} has the same index on {', '.join(index[0])} twice.", at)
            found.append(index)
        searched = [name for _, name in table.searched]
        for name in searched:
            if searched.count(name) > 1:
                raise Refused("bad_rule", f"{table.name}.{name} has two text indexes.", at)

    @staticmethod
    def can_compare(table, names, what, at):
        for name in names:
            if table.fields[name].type.name not in SORTABLE | {"row"}:
                raise Refused("bad_rule", f"{what} can't use {name!r}, because {table.fields[name].type} values can't be compared.", at)
