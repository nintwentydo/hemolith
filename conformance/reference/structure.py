"""Changes to tables that already exist, and to the rows in them.

Every change is checked first, against the structure the changes before it leave behind. That needs no rows.
Then it runs in its turn, between the other statements, on the rows there are by then.
"""
import re
from dataclasses import dataclass, fields, is_dataclass, replace
from fractions import Fraction
from functools import partial
from types import SimpleNamespace

from . import structure_text as s
from . import text as t
from .check import Checker
from .errors import Refused
from .evaluate import Frame
from .schema import NOW, Ends, Rule, Schema
from .values import INT_LEAST, INT_MOST, Choice, Ref, fits_decimal

CONVERTS = {("int", "decimal"), ("int", "float"), ("decimal", "int")}     # Every type can also become itself, but a vector keeps its length and its measure.


@dataclass(frozen=True)
class Step:
    """One change, ready to run. `schema` is the whole structure once it's done."""
    what: str
    schema: Schema
    acts: tuple = ()        # what to do to the rows
    at: int | None = None   # where the change is in the request

    def run(self, work):
        """Moves the rows along with the structure. Whether they suit it is only asked when the list ends."""
        work.state.schema = self.schema
        work.owing.change += 1
        work.owing.places.append(self.at)
        for act in self.acts:
            act(work)


class Owing:
    """What a list of changes still has to show about the rows once it ends. Fields, tables and unique rules go by when they
    were made, so a new name doesn't matter."""

    def __init__(self):
        self.change = 0         # which change is running, counted from 1
        self.places = []        # where each change is that has run
        self.lost = {}          # each table that lost data without `with data`, to the first change that did it and the refusal
        self.added = {}         # each new field, to the change that added it, and the table's and the field's names in it
        self.required = {}      # the same for each field that stopped being optional, and the last change that did it
        self.uniques = set()    # the unique rules that are new, or had to be built again
        self.checks = []        # (a table, a check to ask), in the order of the request


def settle(work):
    """Ends a list of changes, before anything else reads or changes rows. The rows have to suit the structure it leaves. If
    several things are wrong, they come in this order."""
    owing, work.owing = work.owing, Owing()
    if not owing.change:
        return
    if owing.lost:
        raise min(owing.lost.values(), key=lambda lost: lost[0])[1]
    tables = {table.made: table for table in sorted(work.state.schema.tables.values(), key=lambda table: table.made)
              if table.name in work.state.rows}     # One that a later statement makes has no rows yet.
    ask_new_fields(work, tables, owing)
    for table in tables.values():
        ask_values(work, table, owing)
    rules = [(names, table) for table in tables.values() for names in table.uniques if names.made in owing.uniques]
    for names, table in sorted(rules, key=lambda rule: rule[0].made):
        ask_unique(work, table, names)
    asked = {}
    for made, check in owing.checks:
        if made in tables:
            asked.setdefault(made, set()).add(check)
    for made, wanted in asked.items():
        for check in tables[made].checks:
            if check.made in wanted:
                ask_check(work, tables[made], *check)


def ask_new_fields(work, tables, owing):
    """A new field that has to have a value needs one in every row there is. The change to blame is the one that made it required."""
    empty = [(*max(owing.added[f.made], owing.required.get(f.made, (0,))), table) for table in tables.values() for f in table.fields.values()
             if f.made in owing.added and not f.optional and any(row[f.name] is None for row in work.state.rows[table.name].values())]
    if empty:
        change, called, name, table = min(empty, key=lambda found: found[0])
        raise Refused("not_empty", f"{called} has {len(work.state.rows[table.name])} rows, and {name!r} would need a value in "
                      "each. Give it a default, or mark it optional.", owing.places[change - 1])


def ask_values(work, table, owing):
    """Every value has to fit its field, and a required field needs one. The rows that one change spoils in one field go together,
    and it's always the change that took the value's place away. The earliest one comes first, then the field that was made first."""
    wrong = []
    for f in table.fields.values():
        rows, unfit = work.state.rows[table.name].items(), {}
        for id, row in rows:
            if isinstance(row[f.name], Unfit):
                unfit.setdefault(row[f.name].change, []).append(id)
        missing = [id for id, row in rows if row[f.name] is None and not f.optional]
        for change, found in unfit.items():
            wrong.append((change, f.made, found, f"{len(found)} rows of {table.name} have a {f.name!r} that wouldn't fit."))
        if missing:
            wrong.append((owing.required[f.made][0], f.made, missing, f"{f.name!r} is missing in {len(missing)} rows of {table.name}, so it can't be required yet."))
    if wrong:
        change, _, found, why = min(wrong)
        refuse_rows(Refused("does_not_fit", why, owing.places[change - 1]), table, found)


MOST_LISTED = 10
ARITHMETIC = {"number_overflow", "inexact", "divide_by_zero", "underflow"}


def refuse_rows(why, table, found):
    """Refuses a list because of the rows it found, which are IDs or pairs of them. It lists the first few, lowest first."""
    found = sorted(found)
    why.misfits = {"table": table.name, "count": len(found), "pairs" if isinstance(found[0], list) else "first": found[:MOST_LISTED]}
    raise why


@dataclass(frozen=True)
class Unfit:
    """Stands for a value its field can't hold any more, until the list ends. `change` is the one that took it away. A choice
    that's gone doesn't come back, even if the same list adds one with the same text. A table can, so `was` keeps the row."""
    change: int
    was: Ref | None = None


def bare(tree):
    """A tree without its positions, so the same words in two places are equal. The minus of a zero doesn't count."""
    if isinstance(tree, t.Literal) and tree.kind == "number" and re.fullmatch("-[0.]+(e.*)?", tree.value, re.IGNORECASE):
        tree = replace(tree, value=tree.value[1:])
    if is_dataclass(tree):
        return (type(tree).__name__, *(bare(getattr(tree, f.name)) for f in fields(tree) if f.name not in ("at", "end")))
    return tuple(map(bare, tree)) if isinstance(tree, tuple) else tree


def same_check(one, other):
    """Whether two checks are written the same, whatever their spaces and brackets. `n > 1.0` and `n > 1.00` are two."""
    return bare(t.Parser(one[1]).expression()) == bare(t.Parser(other[1]).expression())


def rewrites(old, new, named):
    """Whether another type means writing a field again in every row. A reference to several tables saves which one it is, so it
    can take another list of them. Choices are saved by their place, so new ones can go at the end, as long as at least one stays.
    `named` says an enum type with a name is on either side, and that always counts."""
    if old.name == new.name == "row":
        return min(len(old.tables), len(new.tables)) == 1
    if old.name == new.name == "enum" and not named:
        stay = tuple(c for c in old.choices if c in new.choices)
        return not stay or new.choices[:len(stay)] != stay
    return True


def convert(value, old, new, change=0):
    """A saved value in another type. Nothing is ever rounded, and a missing value stays missing."""
    if isinstance(value, Unfit):
        return value.was if value.was and value.was.table in new.tables else value
    if value is None or new == old:
        return value
    if new.name == "enum":
        return Choice(new.choices.index(value.text), value.text) if value.text in new.choices else Unfit(change)
    if new.name == "row":
        return value if value.table in new.tables else Unfit(change, value)
    if new.name == "float":
        return float(value) if int(float(value)) == value else Unfit(change)
    if new.name == "decimal":
        return Fraction(value) if fits_decimal(value, new.places) else Unfit(change)
    return int(value) if value.denominator == 1 and INT_LEAST <= value <= INT_MOST else Unfit(change)


def is_change(tree):
    """Whether a statement can be part of a list of changes."""
    return isinstance(tree, (t.Create, t.CreateIndex, *s.OWN))


class Changer:
    """Checks the changes in one request. Changes with nothing between them make a list."""

    def __init__(self, checker):
        self.checker, self.declarer = checker, checker.declarer
        self.fresh = set()      # (table, field) for each field this list added, or has to write again in every row
        self.gone = {}          # what the fields that used a dropped table or type have in its place, to the name it had and where it went
        self.before = None      # when the tables were made that this list started with, or None if there's no list going

    @property
    def schema(self):
        return self.checker.schema

    def statement(self, tree):
        """The plan for one statement, or None if it's for the checker."""
        if is_change(tree) and self.before is None:
            self.before, self.began = {table.made for table in self.schema.tables.values()}, tree.at
        if isinstance(tree, t.Create):
            self.fresh |= {(tree.table, f.name) for f in tree.fields}
        elif not is_change(tree):
            self.end_list()
        if not isinstance(tree, s.OWN):
            return None
        if isinstance(tree, s.CreateType):
            return self.create_type(tree)
        if isinstance(tree, s.Alter):
            name, steps = tree.table, []
            for e in tree.edits:
                steps.append(replace(self.edit(name, tree.table_at, e), at=e.at))
                name = e.to if e.what == "rename to" else name
            return Step("alter table", self.schema, (lambda work: [step.run(work) for step in steps],))
        if isinstance(tree, s.AlterType):
            return replace(self.change_type(tree), at=tree.at)
        self.start()
        return replace({s.DropTable: self.drop_table, s.DropType: self.drop_type, s.DropIndex: self.drop_index}[type(tree)](tree), at=tree.at)

    def end_list(self):
        """What only has to be right once the list ends, because nobody can see it before that."""
        if self.before is None:
            return
        try:
            self.allow()
        except Refused as why:
            if why.code not in ("table_in_use", "type_in_use"):     # Those are about the change that took it away.
                why.since = self.began
            raise
        self.fresh, self.before = set(), None

    def allow(self):
        """Refuses the structure as it is if something in it can't be."""
        for table in self.schema.tables.values():
            for f in table.fields.values():
                for name in filter(self.gone.get, f.type.tables):
                    was, at = self.gone[name]
                    raise Refused("table_in_use", f"{table.name}.{f.name} can still point at {was}, so {was} can't go.", at)
                if f.enum in self.gone:
                    was, at = self.gone[f.enum]
                    raise Refused("type_in_use", f"{table.name}.{f.name} still uses {was}, so {was} can't go.", at)
            if not table.fields:
                raise Refused("bad_rule", f"{table.name} has no fields left, and a table needs one.")
        for name, choices in self.schema.types.items():
            if not choices:
                raise Refused("bad_rule", f"{name} has no choices left, and an enum needs one.")
        for table, f in ((table, f) for table in self.schema.tables.values() for f in table.fields.values()):
            if f.type.name == "enum" and not f.type.choices:
                raise Refused("bad_rule", f"{table.name}.{f.name} has no choices left, and an enum needs one.")
        self.declarer.allowed({table.name for table in self.schema.tables.values() if table.made not in self.before})
        for table in self.schema.tables.values():
            table.checks = [self.read(table, check) for check in table.checks]
            for n, check in enumerate(table.checks):
                if any(same_check(check, other) for other in table.checks[:n]):
                    raise Refused("bad_rule", f"{table.name} has check ({check[1]}) twice.", self.declarer.places.get(("check", check.made)))

    def start(self):
        """Every change works on its own copy, so the steps before it keep the structure they saw."""
        self.checker.schema = self.declarer.schema = self.checker.schema.copy()

    def done(self, what, *acts):
        return Step(what, self.schema, acts)

    def read(self, table, check):
        """Reads a check with the structure the list ends with."""
        said, at = check[1], self.declarer.places.get(("check", check.made))
        try:
            return Rule(Checker(self.schema, {}, said).rule(table, t.Parser(said).expression(), 0), check.made)
        except Refused as error:
            if at is not None:
                raise Refused(error.code, error.message, at + (error.at or 0)) from None
            raise Refused(error.code, f"{table.name} has check ({said}), which wouldn't work any more. {error.message}") from None

    # Finding things

    def field(self, table, name, at):
        if name == "id":
            raise Refused("id_fixed", "Every row keeps its ID, so the field can't change either.", at)
        if name not in table.fields:
            raise self.checker.no_field(table.name, name, table.fields, at)
        return table.fields[name]

    def new_name(self, table, name, at):
        if name == "id" or name in table.fields:
            raise Refused("duplicate_name", f"{table.name} already has something called {name!r}.", at)

    @staticmethod
    def checks_on(table, name):
        """Each check that uses a field, which is each one with that word in it. `date '2020-01-01'` has the word `date`."""
        return [(table.made, check.made) for check in table.checks for said in check[1:] if any(token.kind == "name" and token.text == name for token in t.tokens(said))]

    def checks_between(self, table, f):
        """The checks that use an enum field and another one, whose choices don't change along with it. When a choice goes or gets
        another name, the two can compare another way than they did, although every value stays as it is."""
        others = [x.name for x in table.fields.values() if x.name != f.name and x.type.name == "enum" and not (f.enum and x.enum == f.enum)]
        return [check for check in self.checks_on(table, f.name) if any(check in self.checks_on(table, other) for other in others)]

    @staticmethod
    def keep_choices(table, gone):
        """A check uses a choice if it has that quoted text in it, whichever field the text is for."""
        for _, said in table.checks:
            for token in t.tokens(said):
                if token.kind == "text" and token.text[1:-1].replace("''", "'") in gone:
                    raise Refused("choice_in_check", f"{table.name} has check ({said}), and this would take away {token.text}. Drop the "
                                  "check first.")

    def refuse_checked(self, table, name, at):
        if self.checks_on(table, name):
            raise Refused("field_in_use", f"A check on {table.name} names {name!r}. Drop the check first.", at)

    # Changes to a table

    def edit(self, name, at, e):
        self.start()
        table = self.checker.table(name, at)
        return getattr(self, e.what.replace(" ", "_"))(table, e)

    def add_column(self, table, e):
        new, name = e.value, e.value.name
        self.new_name(table, name, new.at)
        table.fields[name] = f = self.declarer.field(new)
        if new.unique:
            self.declarer.unique(table, (name,), new.at)
        rules = [self.new_check(table, value) for value, _ in new.checks]
        if new.default:
            table.fields[name] = f = replace(f, default=self.checker.starting_value(new, f))
        self.fresh.add((table.name, name))

        def act(work):
            for row in work.state.rows[table.name].values():
                row[name] = work.moment if f.default is NOW else f.default
            work.owing.added[f.made] = work.owing.change, table.name, name
            work.owing.uniques |= {table.uniques[-1].made} if new.unique else set()     # The field has no other rule yet.
            work.owing.checks += [(table.made, check) for check in rules]
        return self.done(e.what, act)

    def new_check(self, table, value):
        """Adds a check, and gives when it was made. It's read when the list ends, so it can name something that isn't there yet."""
        check = Rule((None, self.checker.said(value)))
        table.checks.append(check)
        self.declarer.places["check", check.made] = value.at
        return check.made

    def drop_column(self, table, e):
        name, f = e.name, self.field(table, e.name, e.at)
        self.refuse_checked(table, name, e.at)
        ends = (table.ends.a, table.ends.b) if table.ends else ()
        for used, what in ((any(name in names for names in table.uniques), "A unique rule"), (name in ends, "The ends"),
                           (any(name in fields for _, fields, _ in table.indexes), "An index"),
                           (any(name == field for _, field in table.searched), "A text index"),
                           (name == table.named_by, "Named by")):
            if used:
                raise Refused("field_in_use", f"{what} of {table.name} uses {name!r}. Drop that first.", e.at)
        del table.fields[name]
        self.fresh.discard((table.name, name))

        def act(work):
            rows = work.state.rows[table.name]
            held = sum(row[f.name] is not None for row in rows.values())
            if held and not e.sure and f.made not in work.owing.added:
                work.owing.lost.setdefault(table.made, (work.owing.change, Refused(
                    "loses_data", f"{table.name} has {held} rows with something in {name!r}, and this loses it. Say drop column {name} with "
                    "data if that's what you want.", work.owing.places[-1])))
            for row in rows.values():
                del row[f.name]
        return self.done(e.what, act)

    def rename_to(self, table, e):
        old, new = table.name, e.to
        if new == old:
            return self.done(e.what)
        self.declarer.free_name(new, e.at)

        def now(name):
            return new if name == old else name
        self.schema.tables = {now(name): found for name, found in self.schema.tables.items()}
        table.name = new
        for other in self.schema.tables.values():
            other.fields = {f.name: replace(f, type=replace(f.type, tables=tuple(map(now, f.type.tables))))
                            for f in other.fields.values()}
        self.fresh = {(now(name), field) for name, field in self.fresh}

        def act(work):
            def moved(value):
                if isinstance(value, Unfit) and value.was:
                    return replace(value, was=moved(value.was))
                return Ref(now(value.table), value.id) if isinstance(value, Ref) else value
            state = work.state
            state.used = {now(name): ids for name, ids in state.used.items()}
            state.rows = {now(name): {id: {f: moved(v) for f, v in row.items()} for id, row in rows.items()}
                          for name, rows in state.rows.items()}
            work.gone = set(map(moved, work.gone))
        return self.done(e.what, act)

    def rename_column(self, table, e):
        old, new = e.name, e.to
        self.field(table, old, e.at)
        if new == old:
            return self.done(e.what)
        self.new_name(table, new, e.at)
        self.refuse_checked(table, old, e.at)

        def now(name):
            return new if name == old else name

        def all_now(names):
            return tuple(map(now, names))
        table.fields = {now(name): replace(f, name=now(name)) for name, f in table.fields.items()}
        table.uniques = [Rule(all_now(names), names.made) for names in table.uniques]
        table.indexes = [(n, all_now(fields), all_now(down)) for n, fields, down in table.indexes]
        table.searched = [(n, now(field)) for n, field in table.searched]
        table.ends = table.ends and Ends(now(table.ends.a), now(table.ends.b), table.ends.both_ways)
        table.named_by = now(table.named_by)
        self.fresh = {(table.name, new) if found == (table.name, old) else found for found in self.fresh}

        def act(work):
            rows = work.state.rows[table.name]
            for id, row in rows.items():
                rows[id] = {now(name): value for name, value in row.items()}
        return self.done(e.what, act)

    def type(self, table, e):
        name, f = e.name, self.field(table, e.name, e.at)
        old, new = f.type, self.declarer.type(e.value, waits=False)
        named = self.declarer.enum_name(e.value)
        if (table.name, name) in self.fresh:
            raise Refused("converted_twice", f"This already added {name!r} or converted its values, so give it the type it "
                          "should end up with straight away.", e.at)
        resized = old.name == new.name == "vector" and old != new       # Nothing says what the other numbers would be.
        if old.name != new.name and (old.name, new.name) not in CONVERTS or resized:
            raise Refused("cannot_convert", f"{table.name}.{name} is {self.checker.a(old)}, and that can't become "
                          f"{self.checker.a(new)}. Add another field and fill it in yourself.", e.at)
        if old == new and f.enum == named:
            return self.done(e.what)
        again = rewrites(old, new, f.enum or named)
        if again:
            self.fresh.add((table.name, name))
        default = f.default if f.default is NOW else convert(f.default, old, new)
        if isinstance(default, Unfit) and new.name == "enum":
            raise Refused("choice_in_use", f"{f.default.text!r} is the starting value of {table.name}.{name}, and the new choices "
                          "leave it out.", e.at)
        if isinstance(default, Unfit):
            raise Refused("does_not_fit", f"The starting value of {name!r} doesn't fit {self.checker.a(new)}. Change or drop it "
                          "first.", e.at)
        asked = self.checks_on(table, name) if again else self.checks_between(table, f) if set(old.choices) - set(new.choices) else []
        if new.name == "enum":
            self.keep_choices(table, set(old.choices) - set(new.choices))
        table.fields[name] = f = replace(f, type=new, default=default, enum=named)
        self.declarer.places["inverse", f.made] = e.at
        self.blame_ends(table, e.at)
        # If no row has to be written again, every value stays as it is. So no unique rule has to look at them again either.
        built = self.build_again(table, lambda names: name in names) if again else set()

        def act(work):
            for row in work.state.rows[table.name].values():
                row[name] = convert(row[name], old, new, work.owing.change)
            work.owing.uniques |= built
            work.owing.checks += asked
        return self.done(e.what, act)

    def blame_ends(self, table, at):
        """The ends of a link are looked at once the list ends. If they aren't allowed by then, this is the change to point at."""
        self.declarer.places["ends", table.made] = at

    def set_optional(self, table, e):
        table.fields[e.name] = replace(self.field(table, e.name, e.at), optional=True)
        self.blame_ends(table, e.at)
        return self.done(e.what)

    def drop_optional(self, table, e):
        was = self.field(table, e.name, e.at)
        table.fields[e.name] = f = replace(was, optional=False)
        self.declarer.places["on delete", f.made] = e.at

        def act(work):
            if was.optional:
                work.owing.required[f.made] = work.owing.change, table.name, f.name
        return self.done(e.what, act)

    def set_default(self, table, e):
        f = self.field(table, e.name, e.at)
        table.fields[e.name] = replace(f, default=self.checker.starting_value(SimpleNamespace(default=e.value), f))
        return self.done(e.what)

    def drop_default(self, table, e):
        table.fields[e.name] = replace(self.field(table, e.name, e.at), default=None)
        return self.done(e.what)

    def reference(self, table, e, what):
        f = self.field(table, e.name, e.at)
        if f.type.name != "row":
            raise Refused("bad_field_option", f"Only a reference can have {what}, and {e.name!r} is {self.checker.a(f.type)}.", e.at)
        return f

    def set_on_delete(self, table, e):
        table.fields[e.name] = f = replace(self.reference(table, e, "on delete"), on_delete=e.to)
        self.declarer.places["on delete", f.made] = e.at
        return self.done(e.what)

    def set_inverse(self, table, e):
        if not e.name:
            self.has_pair(table, e.at)
            table.back, self.declarer.places["pair", table.made] = e.to, e.at
            return self.done(e.what)
        table.fields[e.name] = f = replace(self.reference(table, e, "inverse"), back=e.to)
        self.declarer.places["inverse", f.made] = e.at
        return self.done(e.what)

    def drop_inverse(self, table, e):
        if e.name:
            table.fields[e.name] = replace(self.reference(table, e, "inverse"), back=None)
        else:
            self.has_pair(table, e.at)
            table.back = None
        return self.done(e.what)

    @staticmethod
    def has_pair(table, at):
        if not table.ends or not table.ends.both_ways:
            raise Refused("bad_ends", f"{table.name} isn't a link that goes both ways, so it has no pair to name.", at)

    # Rules

    def name_rule(self, table, e, rule):
        if e.name in table.rule_names:
            raise Refused("duplicate_name", f"{table.name} already has a rule called {e.name!r}.", e.at)
        if e.name:
            table.rule_names[e.name] = rule

    def add_unique(self, table, e):
        self.declarer.unique(table, e.names, e.at)
        self.name_rule(table, e, table.uniques[-1].made)
        return self.done(e.what, lambda work: work.owing.uniques.add(table.uniques[-1].made))

    @staticmethod
    def build_again(table, touched):
        """A unique rule that has to be built again counts as made now. Gives when that was, for each one."""
        built = [(names, Rule(names) if touched(names) else names) for names in table.uniques]
        now = {old.made: new.made for old, new in built}
        table.uniques = [new for _, new in built]
        table.rule_names = {name: now.get(made, made) for name, made in table.rule_names.items()}
        return {names.made for names in table.uniques if touched(names)}

    def add_check(self, table, e):
        made = self.new_check(table, e.value)
        self.name_rule(table, e, made)
        return self.done(e.what, lambda work: work.owing.checks.append((table.made, made)))

    def drop_constraint(self, table, e):
        if e.name not in table.rule_names:
            raise Refused("unknown_rule", f"{table.name} has no rule called {e.name!r}. "
                          + self.checker.suggest(e.name, table.rule_names), e.at)
        return self.drop_rule(table, table.rule_names[e.name], e)

    def drop_rule(self, table, made, e):
        """If two rules say the same thing, the one that was made first goes."""
        table.uniques = [rule for rule in table.uniques if rule.made != made]
        table.checks = [rule for rule in table.checks if rule.made != made]
        table.rule_names = {name: rule for name, rule in table.rule_names.items() if rule != made}

        def act(work):
            work.owing.checks = [found for found in work.owing.checks if found[1] != made]
        return self.done(e.what, act)

    def drop_unique(self, table, e):
        for name in e.names:
            self.field(table, name, e.at)
        found = next((names.made for names in table.uniques if sorted(names) == sorted(e.names)), None)
        if found is None:
            raise Refused("unknown_rule", f"{table.name} has no unique ({', '.join(e.names)}).", e.at)
        return self.drop_rule(table, found, e)

    def drop_check(self, table, e):
        wanted = None, self.checker.said(e.value)
        found = next((check.made for check in table.checks if same_check(check, wanted)), None)
        if found is None:
            raise Refused("unknown_rule", f"{table.name} has no check ({self.checker.said(e.value)}).", e.at)
        return self.drop_rule(table, found, e)

    def add_ends(self, table, e):
        self.declarer.name_ends(table, e.value, e.at)
        built = self.build_again(table, partial(pair_in, table))    # Two links that were different one way can be the same pair both ways.
        return self.done(e.what, lambda work: work.owing.uniques.update(built))

    def drop_ends(self, table, e):
        old, ends = e.value, table.ends
        same = ends and ends.both_ways == old.both_ways and (
            {ends.a, ends.b} == {old.a, old.b} if old.both_ways else (ends.a, ends.b) == (old.a, old.b))
        if not same:
            raise Refused("bad_ends", f"Those aren't the ends of {table.name}.", e.at)
        built = self.build_again(table, partial(pair_in, table))    # Each order is a pair of its own now.
        table.ends = table.back = None
        return self.done(e.what, lambda work: work.owing.uniques.update(built))

    def add_named_by(self, table, e):
        self.declarer.name_by(table, e.name, e.at)
        return self.done(e.what)

    def drop_named_by(self, table, e):
        if table.named_by != e.name:
            raise Refused("bad_rule", f"{table.name} isn't named by {e.name!r}.", e.at)
        table.named_by = None
        return self.done(e.what)

    # Choices

    def own_choices(self, table, e):
        f = self.field(table, e.name, e.at)
        if f.type.name != "enum" or f.enum:
            raise Refused("bad_field_option", f"{e.name!r} doesn't have choices of its own. " + (
                f"Use alter type {f.enum}." if f.enum else f"It's {self.checker.a(f.type)}."), e.at)
        return [(table, f)]

    def add_value(self, table, e):
        return self.change_choices(self.own_choices(table, e), e)

    rename_value = drop_value = add_value

    def change_choices(self, fields, e, type_name=None):
        """Changes one list of choices, and every field that uses it."""
        old = self.schema.types[type_name] if type_name else fields[0][1].type.choices
        if e.what != "add value" and e.choice not in old:
            raise Refused("unknown_choice", f"{e.choice!r} isn't one of the choices, which are {', '.join(old)}.", e.at)
        if e.what == "rename value" and e.to == e.choice:
            return self.done(e.what)
        if e.what != "drop value":
            if e.to in old:
                raise Refused("duplicate_name", f"{e.to!r} is already one of the choices.", e.at)
            self.good_choices(((e.to, e.at),))

        if e.what != "add value":
            for table, _ in fields:
                self.keep_choices(table, {e.choice})

        def now(text):
            return e.to if e.what == "rename value" and text == e.choice else text
        if e.what == "drop value":
            new = tuple(c for c in old if c != e.choice)
            for table, f in fields:
                if f.default and f.default.text == e.choice:
                    raise Refused("choice_in_use", f"{e.choice!r} is the starting value of {table.name}.{f.name}.", e.at)
        else:
            new = (*map(now, old), *((e.to,) if e.what == "add value" else ()))
        if type_name:
            self.schema.types[type_name] = new
        places = {text: Choice(n, text) for n, text in enumerate(new)}
        for table, f in fields:
            table.fields[f.name] = replace(f, type=replace(f.type, choices=new), default=f.default and places[now(f.default.text)])

        def act(work, table, f, asked):
            for row in work.state.rows[table.name].values():
                if isinstance(row[f.name], Choice):
                    row[f.name] = places.get(now(row[f.name].text), Unfit(work.owing.change))
            work.owing.checks += asked
        return self.done(e.what, *(partial(act, table=table, f=f, asked=self.checks_between(table, f) if e.what != "add value" else [])
                                   for table, f in fields))

    def good_choices(self, choices):
        return self.declarer.type(SimpleNamespace(type="enum", details=choices)).choices

    def create_type(self, tree):
        """Like create table, it adds to the structure that's there, because nothing before it could have used the name."""
        self.new_type_name(tree.type, tree.type_at)
        self.schema.types[tree.type] = self.good_choices(tree.choices)
        return Step("create type", self.schema)

    def new_type_name(self, name, at):
        if name.lower() in t.TYPES:
            raise Refused("reserved_name", f"{name!r} is a type already, so it can't name another one.", at)
        if name.lower() == "by":
            raise Refused("reserved_name", "An enum type can't be called 'by'. In create table, named by says which field a row goes by.", at)
        self.declarer.free_name(name, at)

    def known_type(self, name, at):
        if name not in self.schema.types:
            raise Refused("unknown_type", f"There's no enum type called {name!r}. " + self.checker.suggest(name, self.schema.types), at)
        return [(table, f) for table in self.schema.tables.values() for f in table.fields.values() if f.enum == name]

    def change_type(self, tree):
        self.start()
        name, e = tree.type, tree.edit
        fields = self.known_type(name, tree.type_at)
        if e.what != "rename to":
            return self.change_choices(fields, e, name)
        if e.to == name:
            return self.done(e.what)
        self.new_type_name(e.to, e.at)
        self.schema.types = {e.to if n == name else n: choices for n, choices in self.schema.types.items()}
        for table, f in fields:
            table.fields[f.name] = replace(f, enum=e.to)
        return self.done(e.what)

    def drop_type(self, tree):
        fields, left = self.known_type(tree.type, tree.type_at), self.leave(tree.type, tree.at)
        for table, f in fields:
            table.fields[f.name] = replace(f, enum=left)
        del self.schema.types[tree.type]
        return self.done("drop type")

    # Tables and indexes

    def leave(self, name, at):
        """What a field that used a dropped table or type has in its place. It's only a mistake if it's still there when the list
        ends. It can't be a name, so another table or type with the same one doesn't bring it back."""
        left = f"{name} (dropped {len(self.gone) + 1})"
        self.gone[left] = name, at
        return left

    def drop_table(self, tree):
        table = self.checker.table(tree.table, tree.table_at)
        name, left = table.name, self.leave(table.name, tree.at)
        del self.schema.tables[name]
        for other, f in self.schema.references():
            tables = tuple(left if target == name else target for target in f.type.tables)
            other.fields[f.name] = replace(f, type=replace(f.type, tables=tables))
        self.fresh = {found for found in self.fresh if found[0] != name}

        def act(work):
            rows = work.state.rows[name]
            work.owing.lost.pop(table.made, None)      # Whatever this list took from it before doesn't matter any more.
            if rows and not tree.sure:
                work.owing.lost[table.made] = work.owing.change, Refused(
                    "loses_data", f"{name} has {len(rows)} rows. Say drop table {name} with data if you want to lose them.", work.owing.places[-1])
            del work.state.rows[name], work.state.used[name]
            for rows in work.state.rows.values():
                for row in rows.values():       # Another table with this name wouldn't be the same one.
                    row.update({f: Unfit(v.change) for f, v in row.items() if isinstance(v, Unfit) and v.was and v.was.table == name})
                    row.update({f: Unfit(work.owing.change) for f, v in row.items() if isinstance(v, Ref) and v.table == name})
            work.gone = {ref for ref in work.gone if ref.table != name}
        return self.done("drop table", act)

    def drop_index(self, tree):
        for table in self.schema.tables.values() if tree.name else [self.checker.table(tree.table, tree.at)]:
            if tree.text:           # Only its own kind counts, and a text index is on a text field.
                self.declarer.text_field(table, tree.fields[0], tree.at)
            for name in () if tree.name else tree.fields:
                if name not in table.fields:
                    raise self.checker.no_field(table.name, name, table.fields, tree.at)
            for index in table.indexes:
                if index[0] == tree.name if tree.name else not tree.text and index[1:] == (tree.fields, tree.down):
                    table.indexes.remove(index)
                    return self.done("drop index")
            for index in table.searched:
                if index[0] == tree.name if tree.name else tree.text and index[1:] == tree.fields:
                    table.searched.remove(index)
                    return self.done("drop index")
        raise Refused("unknown_index", f"There's no index {tree.name!r}." if tree.name else
                      f"{tree.table} has no {'text ' if tree.text else ''}index on {', '.join(tree.fields)}.", tree.at)


def ask_check(work, table, rule, said):
    """Only a definite false fails a check, so a missing value passes. If no row gives one, a row it can't be worked out for
    still refuses the list. That's for the reason the lowest of them gives."""
    wrong, stuck = [], []
    for id in sorted(work.state.rows[table.name]):
        try:
            if work.evaluator.value(rule, Frame({0: Ref(table.name, id)})) is False:
                wrong.append(id)
        except Refused as why:
            why.at = None       # It was a place in the check, and not in the request.
            if why.code not in ARITHMETIC:
                raise
            stuck.append((why, id))
    if wrong:
        refuse_rows(Refused("check_failed", f"{len(wrong)} rows of {table.name} break check ({said})."), table, wrong)
    if stuck:
        why = stuck[0][0]
        refuse_rows(why, table, [id for other, id in stuck if other.code == why.code])


def pair_in(table, names):
    """The two ends, if the link goes both ways and a unique rule holds them."""
    ends = table.ends
    return {ends.a, ends.b} if ends and ends.both_ways and {ends.a, ends.b} <= set(names) else set()


def ask_unique(work, table, names):
    """Rows with a missing value never clash, and a link that goes both ways is the same pair in either order."""
    first, wrong, pair = {}, [], pair_in(table, names)
    for id, row in sorted(work.state.rows[table.name].items()):
        if any(row[n] is None for n in names):
            continue
        key = frozenset(row[n] for n in pair), tuple(row[n] for n in names if n not in pair)
        if key in first:
            wrong.append([first[key], id])
        first.setdefault(key, id)
    if wrong:
        refuse_rows(Refused("unique_clash", f"{len(wrong)} rows of {table.name} repeat the {' and '.join(names)} of another one."), table, wrong)
