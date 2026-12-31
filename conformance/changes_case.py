"""A few requests in a row that change a structure, and what the reference says to them. changes.py makes and checks these."""
from dataclasses import dataclass, field

from . import generate
from .generate import Different, nodes
from .reader import known_codes
from .reference import text as t
from .reference.database import Database
from .reference.errors import Refused
from .shape import write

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


# What the reference says

@dataclass
class Asked(generate.Asked):
    misfits: dict | None = None
    facts: object = None        # the structure it leaves


@dataclass(frozen=True)
class Outcome:
    """What came of one request: nothing to add, or why it was skipped, or which of its changes were."""
    skipped: str = ""
    absent: dict = field(default_factory=dict)      # a change's place in the request, to why nobody could be asked about it
    copied: int = 0             # how many of its deletes were copied from the reference, so nobody else said which rows they reach
    other: tuple = ()           # (our code, theirs), if both are right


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
        return Asked(error.code, None, 0, before, error.blockers, error.misfits, structure)
    except Exception as error:      # Nothing a request says should ever get this far.
        raise Different(f"The reference broke: {error!r}") from None
    return Asked(None, answer, changed, db.dump(), None, None, facts(db.state.schema))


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
