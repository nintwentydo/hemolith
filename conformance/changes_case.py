"""A few requests in a row that change a structure, and what the reference says to them. changes.py makes and checks these."""
import itertools
from dataclasses import dataclass, field

from . import generate
from .generate import Different, nodes
from .reader import known_codes
from .reference import structure_text as s
from .reference import text as t
from .reference.database import Database
from .reference.errors import Refused
from .shape import atoms, is_change, write

# Codes that say the rows don't suit a change. The rest of a request's codes come from its words, or from a change to a row.
ROWS = {"loses_data", "not_empty", "does_not_fit", "unique_clash", "check_failed", "divide_by_zero", "inexact", "number_overflow", "underflow"}
RUNNING = generate.RUNNING | ROWS
STATIC = known_codes() - RUNNING


def by_rows(code, misfits):
    """Whether saved rows are why a change was refused. A number or a default in the words themselves can give the same codes."""
    return code in ("loses_data", "not_empty") or code in ROWS and misfits is not None


@dataclass(frozen=True)
class Next(t.Tree):
    """Goes between two requests. A case keeps them in one tuple, so what cuts a request down can cut these too."""


NEXT = Next(0, 0)


@dataclass(frozen=True)
class Made:
    """What the maker knows about one request: the kinds of its changes, and the one that got it refused."""
    kinds: tuple
    culprit: str | None
    code: str | None


@dataclass(frozen=True)
class Case(generate.Case):
    made: tuple = field(default=(), compare=False)      # Made for each request. It means nothing once the case has been cut.

    @property
    def schema(self):
        return ";\n".join(map(write, self.tables))

    @property
    def requests(self):
        found = [()]
        for tree in self.request:
            found = [*found, ()] if tree == NEXT else [*found[:-1], (*found[-1], tree)]
        return [request for request in found if request]

    @property
    def text(self):
        return "\n\n".join(map(said, self.requests))


def said(request):
    return ";\n".join(map(write, request))


def used(request, params):
    names = {x.name for x in nodes(tuple(request)) if isinstance(x, t.Param)}
    return {k: v for k, v in params.items() if k in names}


# Where a request is refused

WORDS = {t.Create: "create table", t.CreateIndex: "create index", s.CreateType: "create type", s.DropTable: "drop table", s.DropType: "drop type", s.DropIndex: "drop index",
         t.Insert: "insert", t.Update: "update", t.Delete: "delete", t.Select: "select"}


def what(atom):
    """The words that say what one change or statement does, such as `add column` or `alter type drop value`."""
    if isinstance(atom, s.Alter):
        return atom.edits[0].what
    return f"alter type {atom.edit.what}" if isinstance(atom, s.AlterType) else WORDS[type(atom)]


class Places:
    """What the places in a request's text are about. Each change and each other statement has a number, which is its place in `atoms`."""

    def __init__(self, request):
        self.text, self.atoms, self.starts, start = said(request), atoms(request), [], 0
        try:
            self.trees = t.parse(self.text)
        except Refused:         # Then an `alter table` with several changes can't be told apart.
            self.trees = ()
        number = 0
        for i, tree in enumerate(request):
            edits = self.trees[i].edits if self.trees and isinstance(tree, s.Alter) else ()
            last = number + (len(tree.edits) if isinstance(tree, s.Alter) else 1)
            self.starts += [(start, {*range(number, last)}), *((e.at, {number + k}) for k, e in enumerate(edits))]
            start, number = start + len(write(tree)) + len(";\n"), last

    def given(self, error):
        """Where a program's error points, counted from 0. None if it doesn't say."""
        if "line" not in error and "column" not in error:
            return None
        lines, line, column = self.text.split("\n"), error.get("line"), error.get("column")
        if type(line) is not int or type(column) is not int or not 0 < line <= len(lines) or not 0 < column <= len(lines[line - 1]) + 1:
            raise Different(f"Line {line}, column {column} isn't a place in the request.")
        return sum(len(x) + 1 for x in lines[:line - 1]) + column - 1

    def about(self, at):
        """The numbers of what a place could be about. Before the first change in an `alter table`, that's any change in it."""
        return next(found for start, found in reversed(self.starts) if start <= at)

    def refused(self, asked):
        """The numbers of what the reference could mean. What's only asked when a list ends can be about any change in it. Without a place, it's
        a rule about rows that's asked when a list ends, or when the request does."""
        if asked.since is not None:
            return {*itertools.takewhile(lambda n: n < len(self.atoms) and is_change(self.atoms[n]), itertools.count(min(self.about(asked.since))))}
        if asked.at is not None:
            return self.about(asked.at)
        row = asked.code in RUNNING and not by_rows(asked.code, asked.misfits)
        return {n for n, atom in enumerate(self.atoms) if is_change(atom) != row}

    def kinds(self, at):
        """The words for what's at a place. A starting value counts as a kind too, wherever it is."""
        edits = [e for tree in self.trees if isinstance(tree, s.Alter) for e in tree.edits]
        fields = [f for tree in self.trees if isinstance(tree, t.Create) for f in tree.fields] + [e.value for e in edits if e.what == "add column"]
        starting = [f.default for f in fields if f.default] + [e for e in edits if e.what == "set default"]
        return [*(["default"] if any(x.at <= at < x.end for x in starting) else []), *{what(self.atoms[n]) for n in self.about(at)}]


# What the reference says

@dataclass
class Asked(generate.Asked):
    misfits: dict | None = None
    at: int | None = None       # where the request is refused
    since: int | None = None    # where the list starts, if it was only refused once it ended
    facts: object = None        # the structure it leaves


@dataclass(frozen=True)
class Outcome:
    """What came of one request: nothing to add, or why it was skipped, or which of its changes were."""
    skipped: str = ""
    absent: dict = field(default_factory=dict)      # a change's place in the request, to why nobody could be asked about it
    copied: int = 0             # how many of its deletes were copied from the reference, so nobody else said which rows they reach
    other: tuple = ()           # (our code, theirs), if both are right
    placeless: str = ""         # the code of a refusal that didn't say where it was, so nobody could compare that


def facts(schema):
    """Everything the reference knows about a structure, in a form that two databases can be compared by."""
    return {"types": schema.types, "order": list(schema.tables), "tables": {
        table.name: {"fields": list(table.fields.values()), "ways": table.ways, "uniques": table.uniques, "checks": [text for _, text in table.checks],
                     "ends": table.ends, "indexes": table.indexes, "rule names": {name: rule if rule in table.uniques else rule[1:] for name, made in table.rule_names.items()
                                                                        for rule in (*table.uniques, *table.checks) if rule.made == made}, "named by": table.named_by}
        for table in schema.tables.values()}}


def what_differs(ours, theirs):
    for word in ours | theirs:
        a, b = ours.get(word), theirs.get(word)
        if a != b:
            return what_differs(a, b) if isinstance(a, dict) and isinstance(b, dict) else f"{word}: {a} and {b}"
    return ""


def ask(db, request, params):
    before, structure = db.dump(), facts(db.state.schema)
    try:
        answer, changed = db.ask(said(request), used(request, params))
    except Refused as error:
        if db.dump() != before or facts(db.state.schema) != structure:
            raise Different(f"It was refused with {error.code}, and something still changed.") from None
        return Asked(error.code, None, 0, before, error.blockers, error.misfits, error.at, error.since, structure)
    except Exception as error:      # Nothing a request says should ever get this far.
        raise Different(f"The reference broke: {error!r}") from None
    return Asked(None, answer, changed, db.dump(), facts=facts(db.state.schema))


def opened(shape, rows):
    """A new database with a structure made in one go, instead of by changes."""
    first, rest = shape.trees()
    db = Database(most_work=30_000)
    if not first:
        return db
    try:
        db.open(";\n".join(map(write, first)), rows)
        if rest:
            db.ask(said(rest))
    except Refused as error:
        raise Different(f"The rows don't suit the structure they were left with. Opening them gives {error.code}: {error.message}") from None
    return db
