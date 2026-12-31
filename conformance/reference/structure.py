"""Changes to tables that already exist, and to the rows in them.

Every change is checked first, against the structure the changes before it leave behind. That needs no rows.
Then it runs in its turn, between the other statements, on the rows there are by then.
"""
from dataclasses import dataclass, fields, is_dataclass, replace
from fractions import Fraction
from functools import partial
from types import SimpleNamespace

from . import structure_text as s
from . import text as t
from .check import Checker
from .errors import Refused
from .evaluate import Frame
from .schema import NOW, Ends, Field, Schema, Unique, Way
from .values import INT_LEAST, INT_MOST, Choice, Ref, fits_decimal

CONVERTS = {("int", "decimal"), ("int", "float"), ("decimal", "int")}     # Every type can also become itself.


@dataclass(frozen=True)
class Step:
    """One change, ready to run. `schema` is the whole structure once it's done."""
    what: str
    schema: Schema
    acts: tuple = ()        # what to do to the rows

    def run(self, work):
        """Moves the rows along with the structure. Whether they suit it is only asked when the list ends."""
        work.state.schema = self.schema
        work.owing.change += 1
        for act in self.acts:
            act(work)


class Owing:
    """What a list of changes still has to show about the rows once it ends. Fields, tables and unique rules go by when they
    were made, so a new name doesn't matter."""

    def __init__(self):
        self.change = 0         # which change is running, counted from 1
        self.added = {}         # each new field, to the change that added it
        self.required = {}      # each field that stopped being optional, to the last change that did it
        self.uniques = set()    # the unique rules that are new, or had to be built again
        self.checks = []        # (a table, the text of a check to ask), in the order of the request


def settle(work):
    """Ends a list of changes, before anything else reads or changes rows. The rows have to suit the structure it leaves. If
    several things are wrong, they come in this order. Losing data comes before all of them, so that's refused on the spot."""
    owing, work.owing = work.owing, Owing()
    if not owing.change:
        return
    tables = {table.made: table for table in sorted(work.state.schema.tables.values(), key=lambda table: table.made)
              if table.name in work.state.rows}     # One that a later statement makes has no rows yet.
    ask_new_fields(work, tables, owing)
    for table in tables.values():
        ask_values(work, table, owing)
    rules = [(names, table) for table in tables.values() for names in table.uniques if names.made in owing.uniques]
    for names, table in sorted(rules, key=lambda rule: rule[0].made):
        ask_unique(work, table, names)
    asked = {}
    for made, said in owing.checks:
        if made in tables:
            asked.setdefault(made, set()).add(said)
    for made, wanted in asked.items():
        for rule, said in tables[made].checks:
            if said in wanted:
                ask_check(work, tables[made], rule, said)


def ask_new_fields(work, tables, owing):
    """A new field that has to have a value needs one in every row there is."""
    empty = [(owing.added[f.made], table, f) for table in tables.values() for f in table.fields.values()
             if f.made in owing.added and not f.optional and any(row[f.name] is None for row in work.state.rows[table.name].values())]
    if empty:
        _, table, f = min(empty, key=lambda found: found[0])
        raise Refused("not_empty", f"{table.name} has {len(work.state.rows[table.name])} rows, and {f.name!r} would need a value in "
                      "each. Give it a default, or mark it optional.")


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
            wrong.append((owing.required[f.made], f.made, missing, f"{f.name!r} is missing in {len(missing)} rows of {table.name}, so it can't be required yet."))
    if wrong:
        *_, found, why = min(wrong)
        refuse_rows(Refused("does_not_fit", why), table, found)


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
    """A tree without its positions, so the same words in two places are equal."""
    if is_dataclass(tree):
        return (type(tree).__name__, *(bare(getattr(tree, f.name)) for f in fields(tree) if f.name not in ("at", "end")))
    return tuple(map(bare, tree)) if isinstance(tree, tuple) else tree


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


class Changer:
    """Checks the changes in one request. Changes with nothing between them make a list."""

    def __init__(self, checker):
        self.checker, self.declarer = checker, checker.declarer
        self.fresh = set()      # (table, field) for each field this list added, or has to write again in every row
        self.gone = {}          # what the fields that used a dropped table or type have in its place, to the name it had
        self.places = {}        # (table, text) for each check in this request, to where it is
        self.going = False      # whether there's a list that hasn't ended yet

    @property
    def schema(self):
        return self.checker.schema

    def statement(self, tree):
        """The plan for one statement, or None if it's for the checker."""
        if isinstance(tree, (t.Create, *s.OWN)):
            self.going = True
        if isinstance(tree, t.Create):
            self.fresh |= {(tree.table, f.name) for f in tree.fields}
        elif not isinstance(tree, (t.CreateIndex, *s.OWN)):
            self.end_list()
        if not isinstance(tree, s.OWN):
            return None
        if isinstance(tree, s.CreateType):
            return self.create_type(tree)
        if isinstance(tree, s.Alter):
            name, steps = tree.table, []
            for e in tree.edits:
                steps.append(self.edit(name, tree.table_at, e))
                name = e.to if e.what == "rename to" else name
            return Step("alter table", self.schema, (lambda work: [step.run(work) for step in steps],))
        if isinstance(tree, s.AlterType):
            return self.change_type(tree)
        self.start()
        return {s.DropTable: self.drop_table, s.DropType: self.drop_type, s.DropIndex: self.drop_index}[type(tree)](tree)

    def end_list(self):
        """What only has to be right once the list ends, because nobody can see it before that."""
        if not self.going:
            return
        for table in self.schema.tables.values():
            for f in table.fields.values():
                for name in filter(self.gone.get, f.type.tables):
                    raise Refused("table_in_use", f"{table.name}.{f.name} can still point at {self.gone[name]}, so {self.gone[name]} can't go.")
                if f.enum in self.gone:
                    raise Refused("type_in_use", f"{table.name}.{f.name} still uses {self.gone[f.enum]}, so {self.gone[f.enum]} can't go.")
            if not table.fields:
                raise Refused("bad_rule", f"{table.name} has no fields left, and a table needs one.")
        for name, choices in self.schema.types.items():
            if not choices:
                raise Refused("bad_rule", f"{name} has no choices left, and an enum needs one.")
        for table, f in ((table, f) for table in self.schema.tables.values() for f in table.fields.values()):
            if f.type.name == "enum" and not f.type.choices:
                raise Refused("bad_rule", f"{table.name}.{f.name} has no choices left, and an enum needs one.")
        for table in self.schema.tables.values():
            table.checks = [self.read(table, said) for _, said in table.checks]
        self.fresh, self.going = set(), False

    def start(self):
        """Every change works on its own copy, so the steps before it keep the structure they saw."""
        self.checker.schema = self.declarer.schema = self.checker.schema.copy()

    def done(self, what, *acts):
        return Step(what, self.schema, acts)

    def read(self, table, said):
        """Reads a check with the structure the list ends with."""
        try:
            return Checker(self.schema, {}, said).rule(table, t.Parser(said).expression(), 0)
        except Refused as error:
            if (table.made, said) in self.places:
                raise Refused(error.code, error.message, self.places[table.made, said] + (error.at or 0)) from None
            raise Refused(error.code, f"{table.name} has check ({said}), which wouldn't work any more. {error.message}") from None

    # Finding things

    def field(self, table, name, at):
        if name == "id":
            raise Refused("id_fixed", "Every row keeps its ID, so the field can't change either.", at)
        if name not in table.fields:
            raise self.checker.no_field(table.name, name, table.fields, at)
        return table.fields[name]

    def new_name(self, table, name, at):
        if name == "id" or name in table.fields or name in table.ways:
            raise Refused("duplicate_name", f"{table.name} already has something called {name!r}.", at)

    @staticmethod
    def checks_on(table, name):
        """The text of each check that uses a field, which is each one with that word in it. `date '2020-01-01'` has the word `date`."""
        return [said for _, said in table.checks if any(token.kind == "name" and token.text == name for token in t.tokens(said))]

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

    def back_name(self, table, field):
        """The name of the way back through a reference, or through a pair if there's no field."""
        ways = [found for t in self.schema.tables.values() for found in t.ways.items()] + [found for _, _, *found in self.declarer.waiting]
        return next((name for name, way in ways if way == Way(table, field)), None)

    def drop_way(self, table, field):
        for other in self.schema.tables.values():
            other.ways = {name: way for name, way in other.ways.items() if way != Way(table, field)}
        self.declarer.waiting = [found for found in self.declarer.waiting if found[3] != Way(table, field)]

    def move_ways(self, move):
        for other in self.schema.tables.values():
            other.ways = {name: move(way) for name, way in other.ways.items()}
        self.declarer.waiting = [(target, at, name, way and move(way)) for target, at, name, way in self.declarer.waiting]

    # Changes to a table

    def edit(self, name, at, e):
        self.start()
        table = self.checker.table(name, at)
        return getattr(self, e.what.replace(" ", "_"))(table, e)

    def add_column(self, table, e):
        new, name = e.value, e.value.name
        self.new_name(table, name, new.at)
        f = Field(name, self.declarer.type(new), new.optional, None, new.on_delete or "restrict", self.declarer.enum_name(new))
        table.fields[name] = f
        self.fits_delete_rule(f, new.on_delete_at)
        for target in f.type.tables if new.inverse else ():
            self.declarer.way(target, new.inverse, Way(table.name, name), new.inverse_at)
        if new.unique:
            self.declarer.unique(table, (name,), new.at)
        rules = [self.new_check(table, value, at) for value, at in new.checks]
        if new.default:
            table.fields[name] = f = replace(f, default=self.checker.starting_value(new, f))
        self.fresh.add((table.name, name))

        def act(work):
            for row in work.state.rows[table.name].values():
                row[name] = work.moment if f.default is NOW else f.default
            work.owing.added[f.made] = work.owing.change
            work.owing.uniques |= {table.uniques[-1].made} if new.unique else set()     # The field has no other rule yet.
            work.owing.checks += [(table.made, said) for said in rules]
        return self.done(e.what, act)

    def new_check(self, table, value, at):
        """Adds a check, and gives its text. It's read when the list ends, so it can name something that isn't there yet."""
        said = self.checker.said(value)
        if self.find_check(table, value):
            raise Refused("bad_rule", f"{table.name} already has check ({said}).", at)
        table.checks.append((None, said))
        self.places[table.made, said] = value.at
        return said

    @staticmethod
    def find_check(table, value):
        """The text of the check that says the same as this one, whatever its spaces and brackets."""
        return next((said for _, said in table.checks if bare(t.Parser(said).expression()) == bare(value)), None)

    def drop_column(self, table, e):
        name, f = e.name, self.field(table, e.name, e.at)
        self.refuse_checked(table, name, e.at)
        ends = (table.ends.a, table.ends.b) if table.ends else ()
        for used, what in ((any(name in names for names in table.uniques), "A unique rule"), (name in ends, "The ends"),
                           (any(name in fields for _, fields, _ in table.indexes), "An index"),
                           (name == table.named_by, "Named by")):
            if used:
                raise Refused("field_in_use", f"{what} of {table.name} uses {name!r}. Drop that first.", e.at)
        self.drop_way(table.name, name)
        del table.fields[name]
        self.fresh.discard((table.name, name))

        def act(work):
            rows = work.state.rows[table.name]
            if rows and not e.sure and f.made not in work.owing.added:
                raise Refused("loses_data", f"{table.name} has {len(rows)} rows, and this loses their {name!r}. Say drop column "
                              f"{name} with data if that's what you want.")
            for row in rows.values():
                del row[f.name]
        return self.done(e.what, act)

    def rename_to(self, table, e):
        old, new = table.name, e.to
        if new == old:
            return self.done(e.what)
        self.declarer.free_name(new, e.at)
        for other, f in self.schema.references():       # It can name a table that hasn't come yet.
            if {old, new} <= set(f.type.tables):
                raise Refused("duplicate_name", f"{other.name}.{f.name} would name {new} twice.", e.at)

        def now(name):
            return new if name == old else name
        self.schema.tables = {now(name): found for name, found in self.schema.tables.items()}
        table.name = new
        for other in self.schema.tables.values():
            other.fields = {f.name: replace(f, type=replace(f.type, tables=tuple(map(now, f.type.tables))))
                            for f in other.fields.values()}
        self.move_ways(lambda way: Way(now(way.table), way.field))
        self.fresh = {(now(name), field) for name, field in self.fresh}
        self.declarer.finish_waiting(table)     # A reference might have named it already.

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
        table.uniques = [Unique(all_now(names), names.made) for names in table.uniques]
        table.rule_names = {n: rule if isinstance(rule, str) else all_now(rule) for n, rule in table.rule_names.items()}
        table.indexes = [(n, all_now(fields), all_now(down)) for n, fields, down in table.indexes]
        table.ends = table.ends and Ends(now(table.ends.a), now(table.ends.b), table.ends.both_ways)
        table.named_by = now(table.named_by)
        self.move_ways(lambda way: Way(table.name, new) if way == Way(table.name, old) else way)
        self.fresh = {(table.name, new) if found == (table.name, old) else found for found in self.fresh}

        def act(work):
            rows = work.state.rows[table.name]
            for id, row in rows.items():
                rows[id] = {now(name): value for name, value in row.items()}
        return self.done(e.what, act)

    def type(self, table, e):
        name, f = e.name, self.field(table, e.name, e.at)
        old, new = f.type, self.declarer.type(e.value)
        named = self.declarer.enum_name(e.value)
        if old.name != new.name and (old.name, new.name) not in CONVERTS:
            raise Refused("cannot_convert", f"{table.name}.{name} is {self.checker.a(old)}, and that can't become "
                          f"{self.checker.a(new)}. Add another field and fill it in yourself.", e.at)
        if (table.name, name) in self.fresh:
            raise Refused("converted_twice", f"This already added {name!r} or converted its values, so give it the type it "
                          "should end up with straight away.", e.at)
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
        if new.name == "enum":
            self.keep_choices(table, set(old.choices) - set(new.choices))
        back = self.back_name(table.name, name)
        table.fields[name] = replace(f, type=new, default=default, enum=named)
        if back:
            self.drop_way(table.name, name)
            for target in new.tables:
                self.declarer.way(target, back, Way(table.name, name), e.at)
        self.ends_still_fit(table, e.at)
        # If no row has to be written again, every value stays as it is. So no rule has to look at them again either.
        built = self.build_again(table, lambda names: name in names) if again else set()
        asked = self.checks_on(table, name) if again else []

        def act(work):
            for row in work.state.rows[table.name].values():
                row[name] = convert(row[name], old, new, work.owing.change)
            work.owing.uniques |= built
            work.owing.checks += [(table.made, said) for said in asked]
        return self.done(e.what, act)

    def ends_still_fit(self, table, at):
        """The ends have to go on being required references to one table each, and to the same one if the link goes both ways."""
        if table.ends:
            ends = table.ends
            self.declarer.ends(SimpleNamespace(name=table.name, fields=table.fields),
                               SimpleNamespace(ends=(t.NewEnds(ends.a, ends.b, ends.both_ways, None, 0, at),), fields=()))

    def set_optional(self, table, e):
        table.fields[e.name] = replace(self.field(table, e.name, e.at), optional=True)
        self.ends_still_fit(table, e.at)
        return self.done(e.what)

    def drop_optional(self, table, e):
        was = self.field(table, e.name, e.at)
        table.fields[e.name] = f = replace(was, optional=False)
        self.fits_delete_rule(f, e.at)

        def act(work):
            if was.optional:
                work.owing.required[f.made] = work.owing.change
        return self.done(e.what, act)

    def fits_delete_rule(self, f, at):
        if f.on_delete == "set null" and not f.optional:
            raise Refused("bad_field_option", f"A delete clears {f.name!r}, so it has to be optional.", at)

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
        self.fits_delete_rule(f, e.at)
        return self.done(e.what)

    def set_inverse(self, table, e):
        if not e.name:
            ends = self.pair(table, e.at)
            target, field = table.fields[ends.a].type.tables[0], None
            self.drop_way(table.name, None)
            self.declarer.way(target, e.to, Way(table.name, None), e.at)
            return self.done(e.what)
        f, ends = self.reference(table, e, "inverse"), table.ends
        if ends and ends.both_ways and e.name in (ends.a, ends.b):
            raise Refused("end_inverse", f"{table.name} goes both ways, so a way back from {e.name!r} would miss the links saved "
                          "the other way round. Name the pair instead.", e.at)
        self.drop_way(table.name, e.name)
        for target in f.type.tables:
            self.declarer.way(target, e.to, Way(table.name, e.name), e.at)
        return self.done(e.what)

    def drop_inverse(self, table, e):
        if e.name:
            self.reference(table, e, "inverse")
        else:
            self.pair(table, e.at)
        self.drop_way(table.name, e.name or None)
        return self.done(e.what)

    def pair(self, table, at):
        if not table.ends or not table.ends.both_ways:
            raise Refused("bad_ends", f"{table.name} isn't a link that goes both ways, so it has no pair to name.", at)
        return table.ends

    # Rules

    def name_rule(self, table, e, rule):
        if e.name in table.rule_names:
            raise Refused("duplicate_name", f"{table.name} already has a rule called {e.name!r}.", e.at)
        if e.name:
            table.rule_names[e.name] = rule

    def add_unique(self, table, e):
        self.pair_whole(table, e.names, e.at)
        self.declarer.unique(table, e.names, e.at)
        self.name_rule(table, e, e.names)
        return self.done(e.what, lambda work: work.owing.uniques.add(table.uniques[-1].made))

    @staticmethod
    def build_again(table, touched):
        """A unique rule that has to be built again counts as made now. Gives when that was, for each one."""
        table.uniques = [Unique(names) if touched(names) else names for names in table.uniques]
        return {names.made for names in table.uniques if touched(names)}

    def pair_whole(self, table, names, at):
        ends = table.ends
        if ends and ends.both_ways and len({ends.a, ends.b} & set(names)) == 1:
            raise Refused("one_end_unique", f"{table.name} goes both ways, so a unique rule needs both {ends.a!r} and {ends.b!r}, "
                          "or neither.", at)

    def add_check(self, table, e):
        said = self.new_check(table, e.value, e.at)
        self.name_rule(table, e, said)
        return self.done(e.what, lambda work: work.owing.checks.append((table.made, said)))

    def drop_constraint(self, table, e):
        if e.name not in table.rule_names:
            raise Refused("unknown_rule", f"{table.name} has no rule called {e.name!r}. "
                          + self.checker.suggest(e.name, table.rule_names), e.at)
        return self.drop_rule(table, table.rule_names[e.name], e)

    def drop_rule(self, table, rule, e):
        table.uniques = [names for names in table.uniques if names != rule]
        table.checks = [(node, said) for node, said in table.checks if said != rule]
        table.rule_names = {name: found for name, found in table.rule_names.items() if found != rule}

        def act(work):
            work.owing.checks = [found for found in work.owing.checks if found != (table.made, rule)]
        return self.done(e.what, act)

    def drop_unique(self, table, e):
        for name in e.names:
            self.field(table, name, e.at)
        found = next((names for names in table.uniques if set(names) == set(e.names) and len(names) == len(e.names)), None)
        if found is None:
            raise Refused("unknown_rule", f"{table.name} has no unique ({', '.join(e.names)}).", e.at)
        return self.drop_rule(table, found, e)

    def drop_check(self, table, e):
        found = self.find_check(table, e.value)
        if found is None:
            raise Refused("unknown_rule", f"{table.name} has no check ({self.checker.said(e.value)}).", e.at)
        return self.drop_rule(table, found, e)

    def add_ends(self, table, e):
        new = e.value
        if table.ends:
            raise Refused("bad_ends", f"{table.name} already names its ends. A table has one pair.", e.at)
        backs = [SimpleNamespace(name=name, inverse=self.back_name(table.name, name), inverse_at=e.at) for name in table.fields]
        self.declarer.ends(table, SimpleNamespace(ends=(new,), fields=backs))
        for names in table.uniques:
            self.pair_whole(table, names, e.at)
        built = self.build_again(table, partial(pair_in, table))    # Two links that were different one way can be the same pair both ways.
        return self.done(e.what, lambda work: work.owing.uniques.update(built))

    def drop_ends(self, table, e):
        old, ends = e.value, table.ends
        same = ends and ends.both_ways == old.both_ways and (
            {ends.a, ends.b} == {old.a, old.b} if old.both_ways else (ends.a, ends.b) == (old.a, old.b))
        if not same:
            raise Refused("bad_ends", f"Those aren't the ends of {table.name}.", e.at)
        self.drop_way(table.name, None)
        built = self.build_again(table, partial(pair_in, table))    # Each order is a pair of its own now.
        table.ends = None
        return self.done(e.what, lambda work: work.owing.uniques.update(built))

    def add_named_by(self, table, e):
        self.declarer.name_by(table, e.name, e.at)
        return self.done(e.what)

    def drop_named_by(self, table, e):
        self.field(table, e.name, e.at)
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

        def act(work, table, f):
            for row in work.state.rows[table.name].values():
                if isinstance(row[f.name], Choice):
                    row[f.name] = places.get(now(row[f.name].text), Unfit(work.owing.change))
        return self.done(e.what, *(partial(act, table=table, f=f) for table, f in fields))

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
        fields, left = self.known_type(tree.type, tree.type_at), self.leave(tree.type)
        for table, f in fields:
            table.fields[f.name] = replace(f, enum=left)
        del self.schema.types[tree.type]
        return self.done("drop type")

    # Tables and indexes

    def leave(self, name):
        """What a field that used a dropped table or type has in its place. It's only a mistake if it's still there when the list
        ends. It can't be a name, so another table or type with the same one doesn't bring it back."""
        left = f"{name} (dropped {len(self.gone) + 1})"
        self.gone[left] = name
        return left

    def drop_table(self, tree):
        table = self.checker.table(tree.table, tree.table_at)
        name, left = table.name, self.leave(table.name)
        for field in (*table.fields, None):
            self.drop_way(name, field)
        self.declarer.waiting += [(left, 0, back, way) for back, way in table.ways.items()]     # The way back belongs to the field.
        del self.schema.tables[name]
        for other, f in self.schema.references():
            tables = tuple(left if target == name else target for target in f.type.tables)
            other.fields[f.name] = replace(f, type=replace(f.type, tables=tables))
        self.fresh = {found for found in self.fresh if found[0] != name}

        def act(work):
            rows = work.state.rows[name]
            if rows and not tree.sure:
                raise Refused("loses_data", f"{name} has {len(rows)} rows. Say drop table {name} with data if you want to lose them.")
            del work.state.rows[name], work.state.used[name]
            for rows in work.state.rows.values():
                for row in rows.values():       # Another table with this name wouldn't be the same one.
                    row.update({f: Unfit(v.change) for f, v in row.items() if isinstance(v, Unfit) and v.was and v.was.table == name})
                    row.update({f: Unfit(work.owing.change) for f, v in row.items() if isinstance(v, Ref) and v.table == name})
            work.gone = {ref for ref in work.gone if ref.table != name}
        return self.done("drop table", act)

    def drop_index(self, tree):
        for table in self.schema.tables.values() if tree.name else [self.checker.table(tree.table, tree.at)]:
            for index in table.indexes:
                if index[0] == tree.name if tree.name else index[1:] == (tree.fields, tree.down):
                    table.indexes.remove(index)
                    return self.done("drop index")
        raise Refused("unknown_index", f"There's no index {tree.name!r}." if tree.name else
                      f"{tree.table} has no index on {', '.join(tree.fields)}.", tree.at)


def ask_check(work, table, rule, said):
    """Only a definite false fails a check, so a missing value passes. If no row gives one, a row it can't be worked out for
    still refuses the list. That's for the reason the lowest of them gives."""
    wrong, stuck = [], []
    for id in sorted(work.state.rows[table.name]):
        try:
            if work.evaluator.value(rule, Frame({0: Ref(table.name, id)})) is False:
                wrong.append(id)
        except Refused as why:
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
