"""Makes random tables, rows and requests, and looks for two answers that differ.

python3 conformance/generate.py --against sqlite
python3 conformance/generate.py --against postgres
python3 conformance/generate.py --against "command"

A case is kept as a parse tree, so a failure can be made smaller by cutting parts out of the tree.
"""
import argparse
import dataclasses
import itertools
import json
import math
import operator
import random
import re
import resource
import sys
import time
import types
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[1])
if "--reference" in sys.argv:       # mutants.py points this at a copy with a mistake in it
    import conformance
    copy = types.ModuleType("conformance.reference")
    copy.__path__ = [str(Path(sys.argv[sys.argv.index("--reference") + 1]) / "conformance" / "reference")]
    sys.modules["conformance.reference"] = conformance.reference = copy

from conformance.compare import CLOSE, Difference, Loose, Unsettled, difference, exact_type, follows, key, rows_fit  # noqa: E402
from conformance.databases import Postgres, SQLite, SqlError, decode, tables_from  # noqa: E402
from conformance.reference import text as t  # noqa: E402
from conformance.reference.check import Heading, Local, Minus, Routes, Search, Sum, Total, Turn, Value  # noqa: E402
from conformance.reference.database import Database, reply  # noqa: E402
from conformance.reference.errors import Refused  # noqa: E402
from conformance.reference.evaluate import MOST_WORK, Answer, Evaluator, Ranked, cut  # noqa: E402
from conformance.reference.values import BOOLEAN, INT_MOST, Type, to_json  # noqa: E402
from conformance.reference.serve import cap_memory  # noqa: E402
from conformance.reader import BadQuestion, Codes, known_codes  # noqa: E402
from conformance.targets import Program, Trouble  # noqa: E402
from conformance.to_sql import Disagree, Skip, translate  # noqa: E402

sys.setrecursionlimit(20_000)


def row_id(n):
    return f"019b0000-0000-7000-8000-{n:012x}"


@dataclass(frozen=True)
class Case:
    tables: tuple       # Create and CreateIndex trees
    rows: dict          # table to rows, in the form `open` uses
    request: tuple      # statement trees
    params: dict

    @property
    def schema(self):
        return ";\n".join(map(write, self.tables))

    @property
    def text(self):
        return ";\n".join(map(write, self.request))

    @property
    def floats(self):
        """The fields where 5 and 5.0 are the same, which are floats and vectors."""
        return {(table.table, f.name) for table in self.tables if isinstance(table, t.Create)
                for f in table.fields if f.type in ("float", "vector")}


# From a tree back to text

def write(tree):
    match tree:
        case t.Literal(kind=kind) if kind in t.TYPED:
            return f"{kind} {quote(tree.value)}"
        case t.Literal():
            return {"number": str, "text": quote, "boolean": lambda v: str(v).lower(), "null": lambda v: "null"}[tree.kind](tree.value)
        case t.Param():
            return "$" + tree.name
        case t.Name():
            return tree.name
        case t.Dot():
            return f"{inside(tree.base, 8)}.{tree.name}"
        case t.Star():
            return "*"
        case t.Negative(value=t.Literal(kind="number", value=digits)) if not digits.startswith("-"):
            return f"- ({digits})"      # `- 1` is only a number.
        case t.Negative():
            return f"- {inside(tree.value, 8)}"
        case t.Not():
            return f"not {inside(tree.value, 3)}"
        case t.Arithmetic():
            if len({sign in "+-" for sign, _ in tree.rest}) > 1:        # Only a mistake in the parser mixes the two levels.
                return f"({write(replace(tree, rest=tree.rest[:-1]))}) {tree.rest[-1][0]} {write(tree.rest[-1][1])}"
            level = binding(tree) + 1
            return inside(tree.first, level) + "".join(f" {sign} {inside(x, level)}" for sign, x in tree.rest)
        case t.Compare():
            return f"{inside(tree.left, 5)} {tree.sign} {inside(tree.right, 5)}"
        case t.IsNull():
            return f"{inside(tree.value, 5)} is {'' if tree.wanted else 'not '}null"
        case t.Logic():
            return f" {tree.word} ".join(inside(x, binding(tree) + 1) for x in tree.parts)
        case t.Call():
            how = tree.how + " " if tree.how else ""
            if tree.small is None:
                return f"{tree.name}({how}{', '.join(map(write, tree.args))})"
            star = tree.args and isinstance(tree.args[0], t.Star)
            if star and (how or tree.small.where and not tree.small.alias):     # count(* from s where c) is only another way
                return f"{tree.name}({how}{write(tree.small)})"                 # to say count(s where c), so make both.
            args = how + ", ".join(map(write, tree.args)) + " from " if tree.args else ""
            return f"{tree.name}({args}{write(tree.small)})"
        case t.Small():
            return write(tree.source) + tail(tree)
        case t.Source():
            extra = f", {write(tree.extra)}" if tree.extra else ""
            return tree.table if tree.kind == "table" else f"{tree.kind}({tree.table}{extra})"
        case t.Column():
            named = isinstance(tree.value, (t.Name, t.Dot)) and tree.value.name == tree.heading
            return write(tree.value) + ("" if named else f" as {tree.heading}")
        case t.Select():
            columns = ", ".join(map(write, tree.columns))
            return f"select {'distinct ' if tree.distinct else ''}{columns} from {write(tree.source)}{tail(tree)}"
        case t.Insert():
            return f"insert into {tree.table} set {sets(tree)}"
        case t.Update():
            return f"update {'one ' if tree.one else ''}{tree.table} set {sets(tree)} where {write(tree.where)}"
        case t.Delete():
            return f"delete {'one ' if tree.one else ''}from {tree.table} where {write(tree.where)}"
        case t.Create():
            parts = [*map(write, tree.fields), *(f"unique ({', '.join(n)})" for n, _ in tree.uniques),
                     *(f"check ({write(c)})" for c, _ in tree.checks),
                     *map(write, tree.ends)]
            return f"create table {tree.table} ({', '.join(parts)})"
        case t.CreateIndex():
            return f"create {'text ' if tree.text else ''}index {tree.name + ' ' if tree.name else ''}on {tree.table} ({', '.join(tree.fields)})"
        case t.NewField():
            return write_field(tree)
        case t.NewEnds():
            if tree.both_ways:
                return f"between {tree.a} and {tree.b}" + (f" inverse {tree.inverse}" if tree.inverse else "")
            return f"from {tree.a} to {tree.b}"
    raise AssertionError(tree)


def binding(tree):
    """How tightly an expression holds together. A single thing is 8."""
    match tree:
        case t.Logic():
            return 1 if tree.word == "or" else 2
        case t.Not():
            return 3
        case t.Compare() | t.IsNull():
            return 4
        case t.Arithmetic():
            return 5 if tree.rest and tree.rest[0][0] in "+-" else 6
        case t.Negative():
            return 7
    return 8


def inside(tree, level):
    """In brackets, but only if it needs them. Reading it back then shows a mistake in what binds tighter."""
    return write(tree) if binding(tree) >= level else f"({write(tree)})"


def quote(text):
    return "'" + text.replace("'", "''") + "'"


def sets(tree):
    return ", ".join(f"{name} = {write(value)}" for name, _, value in tree.sets)


def tail(tree):
    parts = f" as {tree.alias}" if tree.alias else ""
    parts += f" where {write(tree.where)}" if tree.where else ""
    if getattr(tree, "group", ()):
        parts += f" group by {', '.join(map(write, tree.group))}"
    if getattr(tree, "having", None):
        parts += f" having {write(tree.having)}"
    if tree.order:
        parts += " order by " + ", ".join(write(x) + (" desc" if down else "") for x, down in tree.order)
    return parts + "".join(f" {word} {write(x)}" for word, x in (("limit", tree.limit), ("offset", tree.offset)) if x)


def write_field(f):
    kind = f.type
    if kind == "decimal":
        kind = f"decimal({f.details[0]})"
    elif kind == "enum":
        kind = f"enum({', '.join(quote(c) for c, _ in f.details)})"
    elif kind == "vector":
        kind = f"vector({f.details[0]}, {f.details[2]})"
    elif kind == "references":
        kind = f"references {' | '.join(n for n, _ in f.details)}"
    return (f"{f.name} {kind}" + (f" inverse {f.inverse}" if f.inverse else "")
            + (f" on delete {f.on_delete}" if f.on_delete else "") + (" unique" if f.unique else "")
            + (" optional" if f.optional else "") + (f" default {write(f.default)}" if f.default else "")
            + "".join(f" check ({write(c)})" for c, _ in f.checks))


# Making cases

VALUES = {
    "int": [0, 0, 1, 1, 2, 2, 3, 5, 7, -1, -4],
    "text": ["A", "A", "B", "C", "a", "", "Zed", "it's", "@x", "e\u0301", "\u00e9", "\uffff", "\U0001f600", "A\0", "A b"],
    "float": [0.0, -0.0, 0.5, 0.5, 1.0, 2.25, -1.5, 8.0],
    "boolean": [True, False],
    "bytes": ["", "00", "00ff", "ff", "0a"],
    "date": ["2026-01-31", "2026-02-28", "2024-02-29", "0001-01-01", "9999-12-31"],
    "time": ["09:30:00", "09:30:00.5", "00:00:00", "23:59:59.999999"],
    "timestamp": ["2026-01-31T09:30:00Z", "2026-01-31T09:30:00.25Z", "2025-12-31T23:59:59Z", "9999-12-31T23:59:59.999999Z"],
    "json": [{"a": 1}, [], [1, None, "x"], "text", 5, False, {"b": {"c": [1.5]}},
             # In a JSON field these say nothing about a row, so it doesn't matter that there's no such table or ID.
             {"table": "Nothing", "id": "019b0000-0000-7000-8000-000000000001"}, {"table": "Shop", "id": "x"}],
}
RARE = {"int": ["9223372036854775807", "-9223372036854775808", 9007199254740991, "9007199254740992", "-9007199254740992"],
        "float": [0.1, 0.2, 0.7, 1e300, -1e300, 5e-324]}
# Texts worth searching, then words to look for. Every character is one that Unicode 15.1 has.
PHRASES = ["red", "Red", "RED blue", "blue", "red red blue", "blue green red", "SKU-1042", "sku1042 red", "SKU 1042", "O'Brien", "Kate O\u2019Brien", "obrien",
           "Caf\u00e9", "cafe\u0301 red", "Stra\u00dfe", "STRASSE blue", "\u6771\u4eac\u90fd", "\u4eac\u90fd red", "\ud55c\uad6d\uc5b4", "\u0e02\u0e49\u0e32\u0e27", "\u0e02\u0e32\u0e27 red", "\u304b\u304d", "\u304c\u304d", "a-b_c.d", "a--b", "",
           "\U0001f600", "x" * 210, "x" * 211]
WORDS = ["red", "blue", "green", "RED", "sku", "1042", "SKU-1042", "sku1042", "O'Brien", "brien", "caf\u00e9", "cafe", "strasse", "Stra\u00dfe", "\u6771\u4eac", "\u4eac\u90fd", "\u4eac",
         "\ud55c\uad6d", "\u0e02\u0e49\u0e32", "\u0e02\u0e32", "\u304b", "\u304c", "a", "zed", "it's", "b-c", "nothing", "x" * 210]
# What goes in a vector. Small halves add up exactly, so no two programs can round a distance in different places. `rankings`
# depends on that, and a test checks it.
STEPS = [0, 0, 1, 1, 2, 3, -1, -2, 0.5, 1.5, -0.5]
SIGNS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge, "!=": operator.ne}
NUMBERS, ORDERED = ("int", "decimal"), ("int", "decimal", "float", "text", "boolean", "enum", "date", "time", "timestamp",
                                        "bytes", "id")
DIFFERENT = (*ORDERED, "table_and_id")      # what `distinct` and `group by` can tell apart


def too_long(value):
    """Whether a number has more digits than a request can hold. A parameter still can."""
    return len(str(value).strip("-").replace(".", "").lstrip("0")) > 28


def lit(kind, value):
    return t.Literal(0, 0, kind, value)


def name(word):
    return t.Name(0, 0, word)


def dot(base, word):
    return t.Dot(0, 0, base, word)


@dataclass
class Place:
    """The rows a name can come from, while a request is being made."""
    table: str | None
    alias: str | None
    outer: "Place | None" = None
    route: dict | None = None


class Maker:
    def __init__(self, seed, writes=True, nul=True, search=True):
        """`search` is for text indexes and vectors."""
        self.rng, self.writes, self.nul, self.searches = random.Random(seed), writes, nul, search

    def chance(self, x):
        return self.rng.random() < x

    def pick(self, items):
        return self.rng.choice(list(items))

    # Tables and rows

    def data(self):
        """Some tables that can hold these rows, and the rows."""
        for tries in range(500):
            self.next_id, self.rare = 1, self.pick([0.02, 0.02, 0.02, 0.02, 0.4])
            creates = list(self.tables())
            self.model = tables_from(";\n".join(map(write, creates)))
            self.rows = {}
            for i, c in enumerate(creates):
                self.rows[c.table] = self.some_rows(c)
                creates[i] = self.with_check(c)
            creates += [index for c in creates for index in (*self.indexes(c), *self.text_indexes(c))]
            self.indexed = {c.table: [] for c in creates}
            for c in creates:
                if isinstance(c, t.CreateIndex) and not c.text:
                    self.indexed[c.table].append(c.fields[0])
            case = Case(tuple(creates), self.rows, (), {})
            try:
                Database().open(case.schema, self.rows)
                return tuple(creates), self.rows
            except Refused as error:
                # Unique rules and checks sometimes don't suit the rows. Anything else is a mistake in here.
                if error.code not in ("unique_clash", "check_failed", "duplicate_name") or tries == 499:
                    raise Different(f"The tables and rows follow every rule, and the reference refuses them with "
                                    f"{error.code}. {error.message}\n{case.schema}\n{json.dumps(self.rows)}") from None
            except Exception as error:
                raise Different(f"The reference broke on some tables and rows: {error!r}\n{case.schema}\n{json.dumps(self.rows)}") from None

    def tables(self):
        names = self.rng.sample(["Shop", "Trip", "Person", "Note", "Item"], self.rng.randint(1, 4))
        made, ways = [], iter(self.rng.sample(["ways", "notes", "trips", "friends", "kids", "marks", "uses", "seen"], 8))
        for i, table in enumerate(names):
            words = self.rng.sample(["name", "kind", "cost", "size", "order", "note", "day", "flag", "rate", "price", "end", "limit", "group", "one"], self.rng.randint(1, 5))
            words += [w for w in ("body", "title", "spot", "near") if self.searches and self.chance(0.25)]
            fields = [self.scalar_field(w) for w in words]
            for w in self.rng.sample(["shop", "parent", "owner", "about"], self.pick([0, 1, 1, 2])):
                targets = self.rng.sample(names[:i + 1], 2 if i and self.chance(0.3) else 1)
                loose = names[i] in targets or self.chance(0.4)
                rule = self.pick(["cascade", "restrict", None, None] + (["set null"] * 2 if loose else []))
                fields.append(self.new_field(w, "references", tuple((x, 0) for x in targets), optional=loose,
                                             inverse=next(ways, None) if self.chance(0.7) else None, on_delete=rule))
            ends, uniques, rules = (), (), ()
            if self.chance(0.65):
                other = self.pick(names[:i + 1]) if self.chance(0.85) else names[0]
                both = self.chance(0.5)
                start = self.pick(names[:i]) if i and self.chance(0.15) and not both else other
                if table not in (start, other):     # A required reference to its own table can't have a first row.
                    # An end of a two-way link can't have a way back of its own. `spoil` asks for one now and then.
                    out, into = (next(ways, None) if not both and self.chance(0.6) else None for _ in range(2))
                    fields += [self.new_field("src", "references", ((start, 0),), inverse=out, on_delete=self.pick(["cascade", None])),
                               self.new_field("dst", "references", ((other, 0),), inverse=into)]
                    ends = (t.NewEnds("src", "dst", both, next(ways, None) if both and self.chance(0.9) else None, 0, 0),)
                    checks = ((self.cost_check(), 0),)
                    if self.chance(0.6) and "toll" not in words:
                        beside = self.chance(0.7)       # The rule can stand beside the field or on its own.
                        fields.append(self.new_field("toll", "int", checks=checks if beside else ()))
                        rules = () if beside else checks
                    if self.chance(0.15):
                        uniques = ((("src", "dst"), 0),)
            made.append(t.Create(0, 0, table, 0, tuple(fields), uniques, rules, ends))
        return tuple(made)

    def indexes(self, create):
        """Some indexes for a table. They never change an answer."""
        able = [f.name for f in create.fields if f.type not in ("json", "vector")]
        picks = [self.rng.sample(able, self.rng.randint(1, min(3, len(able)))) for _ in range(self.pick([0, 0, 1, 2])) if able]
        return [t.CreateIndex(0, 0, self.pick([None, f"{create.table}_{n}"]), 0, create.table, 0, fields)
                for n, fields in enumerate(dict.fromkeys(map(tuple, picks)))]

    def text_indexes(self, create):
        """Text indexes for most of a table's text fields. The model notes which ones can be searched."""
        found, fields = [], self.model[create.table].fields
        for f in create.fields:
            if f.type == "text" and self.searches and self.chance(0.8):
                fields[f.name] = ("text", ("searched",))
                found.append(t.CreateIndex(0, 0, self.pick([None, f"{create.table}_{f.name}"]), 0, create.table, 0, (f.name,), text=True))
        return found

    def cost_check(self):
        """One of the ways to say a cost is never negative."""
        def compare(left, sign, right):
            return t.Compare(0, 0, sign, *(name(x) if x == "toll" else lit("number", x) for x in (left, right)))
        return self.pick([compare("toll", ">=", "0"), compare("toll", ">=", "0"), compare("toll", ">", "-1"), compare("0", "<=", "toll"),
                          compare("-1", "<", "toll"), t.Logic(0, 0, "and", (compare("toll", "!=", "4"), compare("0", "<=", "toll")))])

    def with_check(self, create):
        """Adds a check between two fields, if there are two alike. It's one the table's own rows pass."""
        fields = self.model[create.table].fields
        alike = [(a, b) for a, k in fields.items() for b, other in fields.items() if a != b and k == other
                 and (k[0] in ("int", "float", "text", "date") or k[0] == "row" and len(k[1]) == 1)]
        if not alike or self.chance(0.5):
            return create
        a, b = self.pick(alike)
        read = int if fields[a][0] == "int" else lambda v: v
        pairs = [(read(r[a]), read(r[b])) for r in self.rows[create.table] if None not in (r[a], r[b])]
        signs = {"!=": operator.ne} if fields[a][0] == "row" else SIGNS
        fits = [sign for sign, holds in signs.items() if all(holds(x, y) for x, y in pairs)]
        if not fits:
            return create
        return replace(create, checks=(*create.checks, (t.Compare(0, 0, self.pick(fits), name(a), name(b)), 0)))

    def new_field(self, word, kind, details=(), optional=False, unique=False, default=None, checks=(), inverse=None, on_delete=None):
        return t.NewField(word, 0, kind, details, 0, optional, unique, default, checks, inverse, 0, on_delete, 0)

    def scalar_field(self, word):
        usual = {"name": ["text"], "kind": ["enum"], "cost": ["int"], "size": ["int"], "order": ["int"], "day": ["date"],
                 "flag": ["boolean"], "rate": ["float"], "price": ["decimal"], "limit": ["int"], "one": ["boolean"], "group": ["enum"],
                 "body": ["text"] * 9, "title": ["text"] * 9, "spot": ["vector"] * 20, "near": ["vector"] * 20}
        kind = self.pick(usual.get(word, []) * 3 + ["int", "text", "decimal", "float", "timestamp", "time", "bytes", "json", "date", "enum", "boolean"])
        details = {"decimal": (self.pick("0122234"), 0), "enum": self.pick([(("open", 0), ("paid", 0), ("done", 0)), (("b", 0), ("a", 0))]),
                   "vector": (self.pick("1223"), 0, self.pick(["cosine", "euclidean", "dot"]))}.get(kind, ())
        checks = ()
        if kind == "int" and self.chance(0.2):
            checks = ((t.Compare(0, 0, self.pick([">=", ">", "!="]), name(word), lit("number", "-4")), 0),)
        default = self.starting_value(kind, details) if kind != "vector" and self.chance(0.3) else None
        return self.new_field(word, kind, details, self.chance(0.4), kind in ("int", "text") and self.chance(0.08), default, checks)

    def starting_value(self, kind, details):
        """A literal for `default`. Not now(), because no two programs would agree on it."""
        if kind == "enum":
            return lit("text", self.pick(details)[0])
        if kind == "float":
            return lit("number", self.pick(["0.5", "2", "-1.50", "-0.0", "0"]))
        value = self.value((kind, int(details[0]) if details else ()))
        if kind in ("int", "decimal"):
            huge = "." not in str(value) and abs(int(value)) >= 2**63       # A whole number in the text has to fit an int.
            return lit("number", "7" if huge or too_long(value) else str(value))
        return lit("boolean", value) if kind == "boolean" else lit(kind if kind in t.TYPED and self.chance(0.3) else "text",
                                                                json.dumps(value) if kind == "json" else value)

    def some_rows(self, create):
        table, found = self.model[create.table], []
        repeats = [f.name for f in create.fields if f.type in ("text", "vector") and not f.unique]
        # Seven links from one row to itself make 13,699 routes, which is too much work. Five make 325.
        for _ in range(self.pick([0, 1, 2, 2, 3, 3, 4, 4, 5, 5, *([5, 5] if create.ends else [6, 7])])):
            row = {"id": row_id(self.next_id)}
            for f, kind in table.fields.items():
                row[f] = self.value(kind, found, create.table, f in table.optional)
                while f == "toll" and int(row[f]) < 0:
                    row[f] = self.value(kind)
                if f in repeats and found and self.chance(0.4):     # Then the two rows tie in any search.
                    row[f] = self.pick(found)[f]
                if row[f] is None and f not in table.optional:
                    return found        # Nothing to point at.
            if create.ends and self.chance(0.2) and table.fields["src"] == table.fields["dst"]:
                row["dst"] = row["src"]
            elif create.ends and found and not create.uniques and self.chance(0.3):     # The same two ends again.
                old, swap = self.pick(found), table.fields["src"] == table.fields["dst"] and self.chance(0.5)
                row["src"], row["dst"] = (old["dst"], old["src"]) if swap else (old["src"], old["dst"])
            self.next_id += 1
            found.append(row)
        return found

    def value(self, kind, found=(), own=None, optional=False):
        word, details = kind
        if optional and self.chance(0.35):
            return None
        if word == "row":
            table = self.pick(details)
            rows = found if table == own else self.rows.get(table, ())
            if not rows:
                return None
            id = self.pick(rows)["id"]
            if own in details and self.chance(0.15):
                id = row_id(self.next_id)       # a row that points at itself
                table = own
            return {"table": table, "id": id} if len(details) > 1 else id
        if word == "enum":
            return self.pick(details)
        if word == "decimal":
            whole = self.pick([0, 0, 1, 15, 250, -5, 1000, 999]) if self.chance(0.97) else 2**96 - 1
            digits = str(abs(whole)).rjust(details + 1, "0")
            return ("-" if whole < 0 else "") + (f"{digits[:-details]}.{digits[-details:]}" if details else digits)
        if word == "vector":
            length, measure = details
            found = [self.pick(STEPS) for _ in range(length)]
            return found if any(found) or measure != "cosine" else [1, *found[1:]]
        if word == "text" and self.chance(0.4):
            return " ".join(self.pick(PHRASES) for _ in range(self.pick([1, 1, 2, 3])))
        found = self.pick(RARE[word] if word in RARE and self.chance(self.rare) else VALUES[word])
        return found if self.nul or word != "text" else found.replace("\0", "b")

    # Expressions

    def fields(self, table):
        return [("id", ("id", (table,))), *self.model[table].fields.items()]

    def paths(self, place, deep=True, plain=False):
        """Every (tree, kind) that a dot or a bare name can read from here."""
        found = []
        if place.route:
            rows = [(name(w), (("int", ()) if w == "hops" else ("row", x))) for w, x in place.route.items() if w not in ("nodes", "edges")]
        elif place.table:
            hidden = self.hidden(place.table)
            rows = [(name(w), k) for w, k in self.fields(place.table) if w not in hidden]
            if place.alias and not plain:
                rows += [(dot(name(place.alias), w), k) for w, k in self.fields(place.table) if w not in hidden]
        else:
            rows = []
        around, covered = place.outer, self.own(place)
        while around and not plain:
            if around.alias and around.table and around.alias not in covered:
                rows += [(dot(name(around.alias), w), k) for w, k in self.fields(around.table) if w not in self.hidden(around.table)]
                rows.append((name(around.alias), ("row", (around.table,))))
            covered |= self.own(around)
            around = around.outer
        for tree, kind in rows:
            found.append((tree, kind))
            if deep and kind[0] == "row" and len(kind[1]) == 1:
                found += [(dot(tree, w), k) for w, k in self.fields(kind[1][0]) if w not in self.hidden(kind[1][0])]
        return found + [(dot(tree, "id"), ("table_and_id", kind[1])) for tree, kind in found if kind[0] == "row" and len(kind[1]) > 1]

    def hidden(self, table):
        ends = self.model[table].ends
        return ends[:2] if ends and ends[2] else ()

    def small(self, place):
        """A small table to look in: its tree and the table its rows come from."""
        def often(way, usual):      # Only a two-way link can lead to the same row twice, so go there more.
            return usual if way[1] else usual * 6
        found = [(name(x), x) for x in self.model]
        bases = [(tree, kind[1][0]) for tree, kind in self.paths(place, deep=False) if kind[0] == "row" and len(kind[1]) == 1]
        if place.table:
            for w, way in self.model[place.table].ways.items():
                found += [(name(w), self.rows_of(way, place.table))] * often(way, 4)
        if place.route and "edges" in place.route:
            found += [(name(w), place.route[w][0]) for w in ("nodes", "edges") if w in place.route] * 8
        for tree, table in bases:
            for w, way in self.model[table].ways.items():
                found += [(dot(tree, w), self.rows_of(way, table))] * often(way, 2)
        return self.pick(found)

    def rows_of(self, way, owner):
        return way[0] if way[1] else owner

    def constant(self, kind):
        """A literal or parameter that suits a type, and often matches a row."""
        word, details = kind
        value = None
        if word == "table_and_id" or word == "row" and (len(details) > 1 or self.chance(0.2)):
            return self.table_and_id(details)
        if word not in ("id", "row"):
            seen = [row[f] for table in self.model.values() for f, k in table.fields.items() if k == kind
                    for row in self.rows[table.name] if row[f] is not None]
            value = self.pick(seen) if seen and self.chance(0.75) else self.value(kind)
            if word == "json" and self.chance(0.6):
                value = self.pick(VALUES["json"][-2:])
        else:
            rows = self.rows.get(details[0], ())
            value = self.pick(rows)["id"] if rows else row_id(999)
            value = value.upper() if self.chance(0.1) else value
        if value is None:
            return lit("text", row_id(999))
        written = word in ("int", "decimal", "boolean", "float") and (word != "float" or value == round(value, 3) and abs(value) < 1e6)
        if word == "vector":
            return self.param(value) if self.chance(0.5) else self.param(json.dumps(value)) if self.chance(0.2) else lit("text", json.dumps(value))
        if word == "json" or self.chance(0.25) or word == "decimal" and too_long(value) or not written and word in ("int", "decimal", "float"):
            return self.param(value)
        if word == "boolean":
            return lit("boolean", value)
        if word in ("int", "decimal"):
            return lit("number", str(value))
        if word == "float":
            return lit("number", self.pick([f"{value + 0.0:.2f}", str(int(value)) if value == int(value) else f"{value:.3f}",
                                            f"{value + 0.0:.3e}".replace("e+0", self.pick(["e", "E+", "e0"]))]))
        typed = {"id": "uuid", "row": "uuid"}.get(word, word)
        return lit(typed if typed in t.TYPED and self.chance(0.3) else "text", value)

    def table_and_id(self, tables):
        """A parameter for a row of one of these tables. Now and then the row isn't there."""
        table = self.pick(tables)
        rows = self.rows.get(table, ())
        id = self.pick(rows)["id"] if rows and self.chance(0.9) else row_id(self.pick([1, 2, 999]))
        return self.param({"table": table, "id": id.upper() if self.chance(0.1) else id})

    def any_row(self):
        """A parameter that says a table and an ID, with nothing beside it that asks for a row."""
        table = self.pick(self.model)
        return self.table_and_id((table,)), ("table_and_id", (table,))

    def param(self, value):
        word = f"p{len(self.params) + 1}"
        self.params[word] = value
        return t.Param(0, 0, word)

    def number(self, place, depth):
        """An int or decimal."""
        roll = self.rng.random()
        paths = [tree for tree, kind in self.paths(place) if kind[0] in NUMBERS]
        if depth <= 0 or roll < 0.45:
            return self.pick(paths) if paths and self.chance(0.8) else lit("number", self.pick(["0", "1", "2", "-1", "1.5", "10", "0.25"]))
        if roll < 0.7:
            signs = self.pick(["+-", "+-", "*", "*/"])      # one level of signs, since brackets hold the rest
            rest = tuple((self.pick(signs), self.number(place, depth - 1)) for _ in range(self.pick([1, 1, 2])))
            return t.Arithmetic(0, 0, self.number(place, depth - 1), rest)
        if roll < 0.75:
            return t.Negative(0, 0, self.number(place, depth - 1))
        return self.little_total(place, depth)

    def little_total(self, place, depth, floats=False, rows=False):
        """count, sum, min or max over a small table. `rows` asks for a count of its rows."""
        source, table = self.small(place)
        inner = Place(table, self.alias(table, place), place)
        where = self.condition(inner, depth - 1) if self.chance(0.5) else None
        fn = "count" if rows else self.pick(["count", "count", "sum", "sum", "min", "max", "avg"])
        how, args = "", (t.Star(0, 0),)
        if fn == "count":
            if not rows and self.chance(0.6):
                tree, kind = self.pick(self.paths(inner))
                args, how = (tree,), "distinct" if kind[0] == "row" or kind[0] not in ("json", "vector") and self.chance(0.4) else ""
            else:
                how = "distinct" if self.chance(0.5) else ""        # each row once, or every match
                if not where and not inner.alias:
                    return t.Call(0, 0, "count", how, (source,), None)
        else:
            found = [x for x, k in self.paths(inner) if k[0] == "float"] if floats else []
            arg = self.pick(found) if found else self.number(inner, depth - 1)
            args, how = (arg,), self.how(fn, arg)
        alias = inner.alias
        return t.Call(0, 0, fn, how, args, t.Small(0, 0, source, alias, where))

    def how(self, fn, arg):
        """Adding up through a dot nearly always needs `all`."""
        if fn not in ("sum", "avg"):
            return ""
        return "all" if self.chance(0.9 if any(isinstance(x, t.Dot) for x in nodes(arg)) else 0.2) else ""

    def own(self, place):
        """The names a row has itself, which beat any alias further out."""
        if place.route:
            return set(place.route)
        return {"id", *self.model[place.table].fields, *self.model[place.table].ways} if place.table else set()

    def alias(self, table, place):
        taken, around = set(), place
        while around:
            taken.add(around.alias)
            around = around.outer
        free = [x for x in ("s", "u", "v", "w") if x not in taken]
        if self.chance(0.1):            # A field further in can have the same name, and it wins.
            mine = taken | self.own(Place(table, None))
            free = [w for other in self.model.values() for w in other.fields if w not in mine] or free
        return self.pick(free) if free and self.chance(0.4) else None

    def condition(self, place, depth):
        roll = self.rng.random()
        paths = self.paths(place)
        if self.chance(0.12) and (found := self.looked_for(place)):
            return found
        if depth > 0 and roll < 0.18:
            return t.Logic(0, 0, self.pick(["and", "or"]), tuple(self.condition(place, depth - 1) for _ in range(self.pick([2, 2, 3]))))
        if depth > 0 and roll < 0.27:
            return t.Not(0, 0, self.condition(place, depth - 1))
        if depth > 0 and roll < 0.45:
            source, table = self.small(place)
            inner = Place(table, self.alias(table, place), place)
            where = self.condition(inner, depth - 1) if self.chance(0.75) else None
            return t.Call(0, 0, "exists", "", (), t.Small(0, 0, source, inner.alias, where))
        if depth > 0 and roll < 0.55:
            left, right = self.number(place, depth - 1), self.number(place, depth - 1)
            if self.plain(left, place) == self.plain(right, place):
                right = lit("number", self.pick("0123"))
            return t.Compare(0, 0, self.pick(["=", "!=", "<", "<=", ">", ">="]), left, right)
        if not paths:
            return lit("boolean", self.chance(0.7))
        tree, kind = self.pick(paths)
        if kind[0] == "boolean" and self.chance(0.6):
            return tree
        if roll < 0.65 or kind[0] in ("json", "vector"):
            return t.IsNull(0, 0, self.any_row()[0] if self.chance(0.05) else tree, self.chance(0.5))
        sign = self.pick(["=", "="] + ["!=", "<", "<=", ">", ">="] * (kind[0] in ORDERED) + ["!="])
        plain = self.plain(tree, place)
        same = [x for x, k in paths if self.meets(kind, k, sign) and self.plain(x, place) != plain]
        if same and self.chance(0.3):
            right = self.pick(same)
        elif kind[0] in ("row", "table_and_id") and self.chance(0.4):
            right = self.only_one(self.pick(kind[1]), place)
            right = right if kind[0] == "row" else dot(right, "id")
        elif kind[0] == "id" and sign in ("=", "!=") and self.chance(0.2):
            right = self.table_and_id(kind[1])
        else:
            right = self.constant(kind)
        return t.Compare(0, 0, sign, *((tree, right) if self.chance(0.85) else (right, tree)))

    def looked_for(self, place):
        """A condition that searches, or None if nothing here can be searched. No score or distance lands on these limits."""
        words = [x for x, k in self.paths(place) if k == ("text", ("searched",))]
        if words and self.chance(0.6):
            return t.Call(0, 0, self.pick(["matches", "matches", "matches_all"]), "", (self.pick(words), self.search_words()), None)
        found = self.measured(place)
        if found is None:
            return None
        limit = self.pick(["0", "0.3141", "1.37"] if found.name == "score" else ["0.3141", "1.37", "2.71", "-0.67"])
        return t.Compare(0, 0, self.pick(["<", "<=", ">", ">="]), found, lit("number", limit))

    def measured(self, place, exact=False):
        """A score or a distance from a field that can be read here, or None. `exact` leaves out the ones that programs can
        round in different ways."""
        found = [(x, k) for x, k in self.paths(place) if k[0] == "vector" and not (exact and k[1][1] == "cosine")
                 or k == ("text", ("searched",)) and not exact]
        if not found:
            return None
        tree, kind = self.pick(found)
        if kind[0] == "text":
            return t.Call(0, 0, "score", "", (tree, self.search_words()), None)
        return t.Call(0, 0, "distance", "", (tree, self.constant(kind)), None)

    def search_words(self):
        words = " ".join(self.pick(WORDS) for _ in range(self.pick([1, 1, 2, 3])))
        return self.param(words) if self.chance(0.25) else lit("text", words)

    @staticmethod
    def meets(a, b, sign):
        """Whether these two kinds can be compared. Rows can if they could be from the same table, and so can IDs."""
        ids = ("id", "table_and_id") if sign in ("=", "!=") else ("id",)
        return a == b or any(a[0] in pair and b[0] in pair and set(a[1]) & set(b[1]) for pair in (("row",), ids))

    def plain(self, tree, place):
        """`s.cost` as `cost`, because the two are the same thing."""
        return write(tree).replace(f"{place.alias}.", "") if place.alias else write(tree)

    def only_one(self, table, place):
        """one(…) that usually finds exactly one row."""
        rows = self.rows.get(table, ())
        kinds = dict(self.fields(table))
        hidden = self.hidden(table)
        tests = []
        for row in rows:
            for w, kind in kinds.items():
                if w not in hidden and kind[0] in ("id", "text", "int", "enum") and row.get(w) is not None and sum(r.get(w) == row[w] for r in rows) == 1:
                    value = row[w]
                    tests.append(t.Compare(0, 0, "=", name(w), self.param(value) if self.chance(0.3) else lit("number" if kind[0] == "int" else "text", str(value))))
        where = self.pick(tests) if tests and self.chance(0.95) else self.condition(Place(table, None, place), 0)
        return t.Call(0, 0, "one", "", (), t.Small(0, 0, name(table), None, where))

    def any_value(self, place, depth):
        """Something a column can show, with its kind if that's simple to say."""
        roll = self.rng.random()
        paths = [(x, k) for x, k in self.paths(place) if k[0] != "row"]
        if self.chance(0.1) and (found := self.measured(place)):
            more = [((self.pick("+-*"), lit("number", self.pick(["2", "0.5"]))),), ((self.pick("+-"), self.measured(place)),)]
            return found if self.chance(0.7) else t.Arithmetic(0, 0, found, self.pick(more)), ("float", ())
        if depth > 0 and roll < 0.22:
            return self.list(place, depth), None
        if depth > 0 and roll < 0.42:
            return self.number(place, depth), ("int", ())
        if depth > 0 and roll < 0.5:
            return self.condition(place, depth - 1), ("boolean", ())
        if depth > 0 and roll < 0.54:
            floats = [x for x, k in paths if k[0] == "float"]
            if floats:
                return t.Arithmetic(0, 0, self.pick(floats), ((self.pick("+-*/"), self.pick([*floats, lit("number", "2"), lit("number", "0.5")])),)), ("float", ())
        if depth > 0 and roll < 0.6:
            return self.little_total(place, depth, floats=True), None
        if depth > 0 and roll < 0.64:
            table = self.pick(self.model)
            w, kind = self.pick([x for x in self.fields(table) if x[0] not in self.hidden(table) and x[1][0] != "row"])
            return dot(self.only_one(table, place), w), kind
        if self.chance(0.04):
            return self.any_row()
        both = [(x, k) for x, k in paths if k[0] == "table_and_id"]      # Few tables have one, so pick it more often.
        return self.pick(both if both and self.chance(0.25) else paths) if paths else (lit("number", "1"), ("int", ()))

    def list(self, place, depth):
        source, table = self.small(place)
        inner = Place(table, self.alias(table, place), place)
        how = "distinct" if self.chance(0.2) else ""
        paths = self.paths(inner)
        pool = [x for x, k in paths if k[0] != "row" and (not how or k[0] in DIFFERENT) for _ in range(5 if k[0] == "table_and_id" else 1)]
        pool += [self.any_row()[0]] if self.chance(0.1) else []
        args = tuple(self.pick(pool) if self.chance(0.85) or how else self.list(inner, depth - 1) if depth > 1 else self.number(inner, 0)
                     for _ in range(self.pick([1, 1, 1, 2])))
        order = ()
        if self.chance(0.6):
            keys = [x for x, k in paths if k[0] in ORDERED and (not how or x in args)]
            order = tuple((self.pick(keys), self.chance(0.4)) for _ in range(self.pick([1, 1, 2]) if keys else 0))
            if not how and self.chance(0.15) and (found := self.measured(inner)):
                order = ((found, self.chance(0.5)), *order[1:])
        where = self.condition(inner, depth - 1) if self.chance(0.4) else None
        return t.Call(0, 0, "list", how, args, t.Small(0, 0, source, inner.alias, where, order, *self.page(0.25)))

    def page(self, likely):
        def count(most):
            n = self.rng.randrange(most)
            return self.param(n) if self.chance(0.2) else lit("number", str(n))
        return count(5) if self.chance(likely) else None, count(3) if self.chance(likely / 2) else None

    # Statements

    def request(self):
        self.params = {}
        if self.chance(0.12) and (found := self.search()):
            return found
        if self.writes and self.chance(0.5):
            found = tuple(self.change() for _ in range(self.pick([1, 1, 2, 3])))
            return (*found, self.select()) if self.chance(0.6) else found
        return (self.select(),)

    def search(self):
        """A search the way people write one, for the best or the nearest rows. A change to them can come first. Gives None if
        no table has anything to search."""
        able = [w for w, x in self.model.items() if any(k[0] == "vector" or k == ("text", ("searched",)) for k in x.fields.values())]
        if not able:
            return None
        table = self.pick([w for w in able for _ in range(4 if self.indexed[w] else 1)])
        place = Place(table, None)
        found = self.measured(place)
        looked, wanted = found.args
        texts = [str(row.get(looked.name) or "") for row in self.rows[table]] if isinstance(looked, t.Name) else []
        there = [w for text in texts for w in text.split(" ") if set(w) & set("aeiou1\u4eac\u0e32")]
        if found.name == "score" and there and self.chance(0.7):       # Words that a row has, so there's something to find.
            wanted = lit("text", " ".join(self.pick(there) for _ in range(self.pick([1, 1, 2]))))
            found = dataclasses.replace(found, args=(looked, wanted))
        kept = [self.condition(place, 1)] * self.chance(0.4)
        if found.name == "score" and self.chance(0.6):
            kept.append(t.Call(0, 0, self.pick(["matches", "matches_all"]), "", (looked, wanted), None))
        if self.indexed[table] and self.chance(0.75):       # Then the rows aren't found in the order they were added.
            field = self.pick(self.indexed[table])
            kind = self.model[table].fields.get(field)
            if kind and kind[0] in ORDERED:
                there = [row[field] for row in self.rows[table] if row[field] is not None]
                sign, value = self.pick([">=", ">=", "<=", "="]), self.constant(kind)
                if there and kind[0] in ("int", "text", "date", "boolean") and self.chance(0.7):       # One that keeps a few rows.
                    read = int if kind[0] == "int" else None        # A large one is kept as text.
                    sign, value = self.pick([(">=", min(there, key=read)), ("<=", max(there, key=read)), ("=", max(there, key=there.count))])
                    value = self.param(value)
                kept.append(t.Compare(0, 0, sign, name(field), value))
        where = t.Logic(0, 0, "and", tuple(kept)) if len(kept) > 1 else kept[0] if kept else None
        key = self.made_from(name("a")) if self.chance(0.5) else name("a")
        order = ((key, self.chance(0.5) if key != name("a") else found.name == "score"),) if self.chance(0.8) else ()
        if order and self.chance(0.3):      # What decides between two rows that tie on the first.
            order += ((self.pick([x for x, k in self.paths(place) if k[0] in ORDERED]), self.chance(0.5)),)
        read = t.Select(0, 0, False, (t.Column(name("id"), "id", 0), t.Column(found, "a", 0)), t.Source(0, 0, "table", table, 0),
                        None, 0, where, (), None, order, *self.page(0.4))
        if not self.writes or self.chance(0.5):
            return (read,)
        if isinstance(looked, t.Name) and self.chance(0.6):
            near = t.Compare(0, 0, self.pick([">", ">="]), found, lit("number", self.pick(["0", "0", "0.3141"])))
            sets = ((looked.name, 0, self.constant(self.model[table].fields[looked.name])),)
            return t.Update(0, 0, table, 0, False, sets, near), read
        return self.change(), read

    def made_from(self, heading):
        """Something to sort by that's worked out from a score or a distance. Rows that tie on that tie on this too."""
        some = lit("number", self.pick(["1", "2", "0.5"]))
        return self.pick([t.Negative(0, 0, heading), t.Arithmetic(0, 0, some, (("-", heading),)), t.Arithmetic(0, 0, heading, (("+", heading),)),
                          t.Arithmetic(0, 0, heading, ((self.pick("+-*"), some),)), t.Arithmetic(0, 0, heading, (("*", lit("number", "0")),)),
                          t.IsNull(0, 0, heading, True)])

    def select(self):
        source, place = self.source()
        where = self.condition(place, 2) if self.chance(0.65) else None
        roll = self.rng.random()
        distinct, group, having = False, (), None
        columns, unsorted, worked_out, kinds = [], [], [], {}
        if roll < 0.3:
            keys = [(x, k) for x, k in self.paths(place) if k[0] in (*DIFFERENT, "row")]
            if roll < 0.08:
                key, *more = worked_out = self.group_key(place)
                group = (key, *(x for x, k in self.rng.sample(keys, min(len(keys), self.pick([0, 0, 1]))) if k[0] != "row"))
                columns += [self.pick(worked_out), *(x for x in (*more, *group[1:]) if self.chance(0.5))]
            elif roll < 0.22 and keys:
                group = tuple(x for x, _ in self.rng.sample(keys, min(len(keys), self.pick([1, 1, 2]))))
                kinds = {x: k for x, k in keys}
                for g in group:
                    if kinds[g][0] != "row":
                        columns.append(g)
                    elif len(kinds[g][1]) > 1:
                        columns.append(dot(g, "id"))
                    else:
                        w, k = self.pick([x for x in self.fields(kinds[g][1][0]) if x[1][0] != "row" and x[0] not in self.hidden(kinds[g][1][0])])
                        columns.append(dot(g, w))
                        unsorted += [columns[-1]] * (k[0] not in ORDERED)
                    if self.chance(0.2) and kinds[g][0] in NUMBERS:
                        columns.append(t.Arithmetic(0, 0, g, (("+", lit("number", "1")),)))
            unsorted += [x for x, k in self.paths(place) if k[0] == "table_and_id"]
            columns += [self.total(place) for _ in range(self.pick([1, 1, 2]))]
            if group and self.chance(0.4) or self.chance(0.1):
                left = next((x for x in (self.total(place) for _ in range(9)) if x.name not in ("min", "max")
                             and not any(isinstance(y, t.Call) and y.name in t.SEARCH for y in nodes(x))), None)
                having = left and t.Compare(0, 0, self.pick([">", ">=", "!=", "<"]), left, lit("number", self.pick("0123")))
        else:
            made = [self.any_value(place, 2) for _ in range(self.pick([1, 2, 2, 3]))]
            columns, unsorted, kinds = [x for x, _ in made], [x for x, k in made if not k or k[0] not in ORDERED], dict(made)
            if self.chance(0.2):
                columns.append(self.little_total(place, 1, rows=True))
            distinct = self.chance(0.15)
            if distinct:
                found = [(x, k) for x, k in self.paths(place) if k[0] in DIFFERENT] or [(lit("number", "1"), ("int", ()))]
                made = [self.pick(found) for _ in columns]
                columns, unsorted = [x for x, _ in made], [x for x, k in made if k[0] not in ORDERED]
        named, words = [], iter("abcdefgh")
        for c in columns:
            heading = c.name if isinstance(c, (t.Name, t.Dot)) else None
            if heading is None or heading in [n.heading for n in named] or heading in t.RESERVED or self.chance(0.1):
                heading = next(words)
            named.append(t.Column(c, heading, 0))
        order = ()
        if self.chance(0.6):
            keys = [name(c.heading) for c in named if c.value not in unsorted] * 2 + [c for c in columns if c not in unsorted]
            if not (distinct or roll < 0.3):
                keys += [x for x, k in self.paths(place) if k[0] in ORDERED]
            keys = steady_keys(keys, named, worked_out)
            covered = {name(c.heading) for c in named if c.value in unsorted}   # A heading beats a field of the same name.
            keys = [k for k in keys if k not in covered and any(isinstance(x, t.Name) for x in nodes(k))]    # Not by a constant.
            if not distinct:        # With distinct, only a whole column can be a sort key. Whether a score is 0.5 can turn on its last digit.
                keys += [self.about(name(c.heading), kinds[c.value]) for c in named if kinds.get(c.value) and not is_measured(c.value) and self.chance(0.4)]
            order = tuple((self.pick(keys), self.chance(0.4)) for _ in range(self.pick([1, 1, 2, 3]) if keys else 0))
            if not (distinct or roll < 0.3) and self.chance(0.25) and (found := self.measured(place)):
                order = ((found, self.chance(0.5)), *order[1:])
            near = [name(c.heading) for c in named if is_measured(c.value)]
            if near and not (distinct or roll < 0.3) and self.chance(0.5):
                order = ((self.made_from(self.pick(near)), self.chance(0.5)), *order[1:])
        return t.Select(0, 0, distinct, tuple(named), source, place.alias, 0, where, group, having, order, *self.page(0.25))

    def about(self, heading, kind):
        """A sort key with a heading inside it, such as `x = 3`."""
        roll = self.rng.random()
        if roll < 0.2 or kind[0] in ("json", "vector"):
            return t.IsNull(0, 0, heading, self.chance(0.5))
        if roll < 0.4 and kind[0] in NUMBERS:
            return t.Arithmetic(0, 0, heading, ((self.pick("+-*"), lit("number", self.pick("123"))),))
        sign = self.pick(["=", "=", "!=", *(["<", ">="] if kind[0] in ORDERED else [])])
        sides = heading, self.constant(kind)
        return t.Compare(0, 0, sign, *(sides if self.chance(0.85) else sides[::-1]))

    def group_key(self, place):
        """An expression to group by, then others that hold it."""
        while True:
            if self.chance(0.3):
                key, word = self.condition(place, 1), self.pick(["and", "or"])
                if self.chance(0.6):        # `a and b` can also start a longer run, such as `a and b and count(*) > 1`.
                    key = t.Logic(0, 0, word, (key, self.condition(place, 0)))
                many = t.Compare(0, 0, ">", t.Call(0, 0, "count", "", (t.Star(0, 0),), None), lit("number", "1"))
                run = key.parts if isinstance(key, t.Logic) and key.word == word and self.chance(0.5) else (key,)    # or in brackets
                more = [t.Not(0, 0, key), t.Logic(0, 0, word, (*run, many))]
            else:
                key = self.number(place, 2)
                more = [t.Arithmetic(0, 0, key, ((self.pick("+-*"), lit("number", self.pick("123"))),))]
                if isinstance(key, t.Arithmetic):       # `a + b` can also start a longer sum, such as `a + b + 1`.
                    sign = self.pick("+-" if key.rest[0][0] in "+-" else "*")
                    extra = self.pick([lit("number", self.pick("123")), t.Call(0, 0, "count", "", (t.Star(0, 0),), None)])
                    more = [replace(key, rest=(*key.rest, (sign, extra)))]
            if any(isinstance(x, t.Name) for x in nodes(key)):
                return key, *more

    def total(self, place):
        fn = self.pick(["count", "count", "sum", "sum", "min", "max", "avg"])
        paths = self.paths(place)
        if fn == "count":
            tree, kind = self.any_row() if self.chance(0.12) else self.pick([(t.Star(0, 0), ("star", ())), *paths])
            how = "distinct" if kind[0] == "row" or kind[0] not in ("json", "vector", "star") and self.chance(0.5) else ""
            return t.Call(0, 0, fn, how, (tree,), None)
        if fn in ("min", "max"):
            return t.Call(0, 0, fn, "", (self.pick([x for x, k in paths if k[0] in ORDERED]),), None)
        arg = self.number(place, 1)
        floats = [x for x, k in paths if k[0] == "float"]
        if floats and self.chance(0.4):
            arg = self.pick(floats)
        if self.chance(0.12):
            arg = self.measured(place) or arg
        return t.Call(0, 0, fn, self.how(fn, arg), (arg,), None)

    def source(self):
        links = [x for x in self.model.values() if x.ends]
        if links and self.chance(0.4):
            table = self.pick([x for x in links if self.rows[x.name] or self.chance(0.2)] or links)
            start, end = table.fields[table.ends[0]][1], table.fields[table.ends[1]][1]
            kinds = ["paths"] + (["paths", "reachable", "shortest"] if start == end else [])
            if start == end and "toll" in table.fields:
                kinds += ["cheapest"] * 2
            kind = self.pick(kinds)
            extra = name("toll") if kind == "cheapest" else lit("number", self.pick("1223") if start == end else "1") if kind == "paths" else None
            route = {"start": start, "end": end, "hops": ()}
            if kind != "reachable":
                route |= {"edges": (table.name,), "first": (table.name,), "last": (table.name,)} | ({"nodes": start} if start == end else {})
            return t.Source(0, 0, kind, table.name, 0, extra), Place(None, None, None, route)
        both = [x for x, k in self.model.items() if any(not way[1] for way in k.ways.values())]    # Reached by a two-way link.
        table = self.pick(both if both and self.chance(0.4) else [x for x in self.model if self.rows[x] or self.chance(0.2)] or self.model)
        return t.Source(0, 0, "table", table, 0), Place(table, self.alias(table, None))

    def change(self):
        table = self.model[self.pick(self.model)]
        place = Place(table.name, None)
        action = self.pick(["insert", "update", "update", "delete"])
        if action == "delete":
            return t.Delete(0, 0, table.name, 0, self.chance(0.2), self.condition(place, 1))
        fields = list(table.fields.items())
        if action == "update":
            sets = tuple((w, 0, self.fitting(k, place, w in table.optional)) for w, k in self.rng.sample(fields, min(len(fields), self.pick([1, 1, 2]))))
            return t.Update(0, 0, table.name, 0, self.chance(0.2), sets, self.condition(place, 1))
        sets = [(w, 0, self.fitting(k, Place(None, None), w in table.optional)) for w, k in fields
                if w not in table.optional and w not in table.defaults and self.chance(0.97) or self.chance(0.4)]
        id = row_id(self.pick([500, 501, 502, 503, 504, 505, 1]))
        return t.Insert(0, 0, table.name, 0, (("id", 0, lit("text", id)), *sets))

    def fitting(self, kind, place, optional):
        """A value for a field, which might use the row it's in."""
        word, details = kind
        if optional and self.chance(0.2):
            return lit("null", None)
        if word == "row":
            table = self.pick(details)
            if self.chance(0.3):
                return self.constant(kind)
            same = [x for x, k in self.paths(place) if k[0] in ("row", "id", "table_and_id") and set(k[1]) <= set(details)]
            if same and self.chance(0.3):
                return self.pick(same)
            found = self.only_one(table, place)
            return dot(found, "id") if self.chance(0.3) else found
        same = [x for x, k in self.paths(place) if k == kind or word == k[0] == "vector" and k[1][0] == details[0]]
        if word == "float" and self.chance(0.2) and (found := self.measured(place, exact=True)):
            return found
        if word == "int" and self.chance(0.35):
            return t.Arithmetic(0, 0, self.pick(same) if same else lit("number", "1"), ((self.pick("+-*"), self.pick(same) if same else lit("number", "2")),))
        return self.pick(same) if same and self.chance(0.4) else self.constant(kind)

    def spoil(self, request):
        """Breaks a request in one small way, so refusals get tested too."""
        if self.writes and self.chance(0.08):
            return (self.one_sided(),)
        names = [x for s in request for x in nodes(s) if isinstance(x, t.Name)]
        if not names:
            return request
        old = self.pick(names)
        new = self.pick([name("nothing"), lit("null", None), lit("text", "x"), lit("number", "1.5"), name("id"), dot(old, "id"),
                         self.table_and_id([*self.model, "Nothing"]),
                         *[name(w) for table in self.model.values() for w in [*table.fields, *table.ways]],
                         t.Call(0, 0, "sum", "", (old,), None), t.Call(0, 0, "count", "", (old,), None)])
        return tuple(swap(s, old, new) for s in request)


    def one_sided(self):
        """A new two-way link with a way back from one end or both, which would miss half the links."""
        to = ((self.pick(self.model), 0),)
        out, into = self.pick([("out", None), (None, "back"), ("out", "back")])
        fields = self.new_field("a", "references", to, inverse=out), self.new_field("b", "references", to, inverse=into)
        return t.Create(0, 0, "Pair", 0, fields, (), (), (t.NewEnds("a", "b", True, self.pick([None, "pals"]), 0, 0),))


def is_measured(tree):
    """Whether it's a score or a distance, or a sum that starts with one."""
    return isinstance(tree, t.Call) and tree.name in ("score", "distance") or isinstance(tree, t.Arithmetic) and is_measured(tree.first)


def nodes(tree):
    """Every expression inside a tree."""
    if isinstance(tree, t.Tree):
        yield tree
    if dataclasses.is_dataclass(tree):
        for f in dataclasses.fields(tree):
            yield from nodes(getattr(tree, f.name))
    elif isinstance(tree, tuple):
        for x in tree:
            yield from nodes(x)


def steady_keys(keys, columns, worked_out):
    """The sort keys that mean what they did before the columns had headings. A heading inside a key takes the place of a
    field, so `order by cost + 1` changes if another column is called `cost`. A key that's been grouped by can't hold one."""
    headings = {c.heading for c in columns}
    others = {c.heading for c in columns if c.value != name(c.heading)}
    return [k for k in keys if isinstance(k, t.Name) or not bare_names(k) & (headings if k in worked_out else others)]


def bare_names(tree):
    """The names in a tree that a heading could stand in for, which leaves out functions and dots."""
    if isinstance(tree, t.Name):
        return {tree.name}
    if isinstance(tree, (t.Call, t.Dot)):
        return set()
    if dataclasses.is_dataclass(tree):
        return set().union(*(bare_names(getattr(tree, f.name)) for f in dataclasses.fields(tree)))
    return set().union(*map(bare_names, tree)) if isinstance(tree, tuple) else set()


def swap(tree, old, new):
    if tree is old:
        return new
    if dataclasses.is_dataclass(tree):
        return replace(tree, **{f.name: swap(getattr(tree, f.name), old, new) for f in dataclasses.fields(tree)})
    return tuple(swap(x, old, new) for x in tree) if isinstance(tree, tuple) else tree


# Scores that are only just apart

def nearly(node, columns=()):
    """Whether a float comes from a score or a distance, so two right programs can give it a different last digit."""
    match node:
        case Search():
            return node.function in ("score", "distance")
        case Heading():
            return bool(columns) and nearly(columns[node.index])
        case Sum():
            return any(nearly(n, columns) for n in (node.first, *(n for _, n, _ in node.rest)))
        case Minus() | Turn():
            return nearly(node.value, columns)
        case Total():
            return node.arg is not None and nearly(node.arg)
        case Local():
            return any(map(nearly, node.args))
    return False


def near_type(node):
    """The type of a column, with a `~` wherever a score or a distance goes into it."""
    if node.type.name == "list":
        return dataclasses.replace(node.type, items=tuple(map(near_type, node.args)))
    return Type("float~") if node.type.name == "float" and nearly(node) else node.type


MOST_ORDERS = 2_000     # How many orders of an answer's rows to try. More than that, and the request is skipped and counted.


def reach(value):
    """How low and how high a right program could make a score. Two that are just within the limit can still meet halfway."""
    half = CLOSE / 2 * max(1, abs(value))
    return value - half, value + half


def ties(values, above=-math.inf):
    """Every way that some scores could come out, from the lowest up. Each way is lists of the ones that end up the same."""
    if not values:
        yield []
    for size in range(1, len(values) + 1):
        for chosen in itertools.combinations(values, size):
            least = max(math.nextafter(above, math.inf), *(reach(v)[0] for v in chosen))
            rest = [v for v in values if v not in chosen]
            if all(least <= reach(v)[1] for v in chosen):
                yield from ([chosen, *more] for more in ties(rest, least))


def rankings(values, rough):
    """Every way to put the values of one sort key in order, as a place for each value. If the reference works out exactly the
    same value for two rows, they tie. Only scores that are close and not the same could go either way.

    That's safe because the tables hold small halves, so their sums come out the same in any order. With numbers such as 2**-54,
    one program could find a tie where another doesn't."""
    runs = []
    for v in sorted({v for v in values if v is not None}):
        if rough and runs and reach(v)[0] <= reach(runs[-1][-1])[1]:
            runs[-1].append(v)
        else:
            runs.append([v])
    ways = [few(ties(run)) if len(run) > 1 else [[run]] for run in runs]
    return [{v: place for place, same in enumerate(itertools.chain(*way)) for v in same} for way in few(itertools.product(*ways))]


def few(ways):
    found = list(itertools.islice(ways, MOST_ORDERS + 1))
    if len(found) > MOST_ORDERS:
        raise Skip("too many rows are too close to say what order they come in")
    return found


def right_orders(rows, order, oldest):
    """Every order that a right program could give some rows, from oldest to newest. Each row is the values of its sort keys, and
    `order` says for each key whether it's rough and whether it's desc. An order is groups of rows that can swap."""
    found = {}
    for ranks in few(itertools.product(*(rankings(values, rough) for values, (rough, _) in zip(zip(*rows), order)))):
        places = [tuple((v is None, rank.get(v, 0) * (-1 if down else 1)) for v, rank, (_, down) in zip(row, ranks, order)) for row in rows]
        ages = sorted(range(len(rows)), key=places.__getitem__)
        found[tuple((age,) for age in ages) if oldest else tuple(tuple(same) for _, same in itertools.groupby(ages, places.__getitem__))] = None
    return list(found)


class Near(Evaluator):
    """The reference, with every order that two right programs could give. Rows whose scores are within the limit of each
    other could come either way round, or tie. If their scores are the same, the next sort key decides, and then the oldest is
    first."""
    any_age = False     # True if tied rows can come in any order, because the rows were stored in another one.
    columns, orders = (), None

    def read(self, plan):
        self.columns = plan.columns
        answer = super().read(plan)
        return replace(answer, types=tuple(map(near_type, plan.columns)), rows=self.allowed(answer.rows, plan.offset))

    def list(self, node, frames):
        return self.allowed(super().list(node, frames), node.offset)

    def arrange(self, frames, order, oldest=False):
        """The reference's own order, once it's sure that a right program could give it. If there are others, `orders` has them all."""
        oldest = oldest and not self.any_age
        groups = super().arrange(frames, order, oldest)
        if not frames or not oldest and not any(nearly(node, self.columns) for node, _ in order):
            return groups
        if oldest:      # Its rows come from one table, which holds them in the order they were added.
            ages = {id: age for age, id in enumerate(self.state.rows[frames[0].rows[0].table])}
            frames = sorted(frames, key=lambda f: ages[f.rows[0].id])
        left, self.left = self.left, MOST_WORK      # Looking at the keys again isn't work that the request asked for.
        rows = [[self.value(node, f) for node, _ in order] for f in frames]
        self.left = left
        given = [next(n for n, f in enumerate(frames) if f is frame) for group in groups for frame in group]
        orders = right_orders(rows, [(nearly(node, self.columns), down) for node, down in order], oldest)
        if not any(follows(Loose(tuple((same, len(same)) for same in one)), given, operator.eq) for one in orders):
            raise Different(f"The reference sorts by {order[0][0].said!r}, and its own scores don't allow the order it gives.")
        if len(orders) == 1:
            return [[frames[n] for n in given if n in same] for same in orders[0]]
        self.orders = [[[given.index(n) for n in same] for same in one] for one in orders]
        return [[frames[n] for n in given]]

    def allowed(self, ranked, offset):
        """An answer's rows after its limit and offset, with every order that they can come in."""
        orders, self.orders = self.orders, None
        if not orders or not ranked.groups:
            return ranked
        (members, take), = ranked.groups
        cuts = list(dict.fromkeys(tuple(shown(one, offset, take)) for one in orders))
        if len(cuts) == 1:
            return Ranked(tuple((tuple(members[n] for n in which), some) for which, some in cuts[0]))
        now = sorted(range(len(members)), key=lambda n: not offset <= n < offset + take)        # The reference's own come first.
        return Ranked(((Unsettled((members[n] for n in now), [[(tuple(now.index(n) for n in which), some) for which, some in one] for one in cuts]), take),))


def shown(groups, start, take):
    """Which rows an answer shows from groups that tie, if it leaves out `start` rows and then takes some."""
    at = 0
    for group in groups:
        some = min(at + len(group), start + take) - max(at, start)
        at += len(group)
        if some > 0:
            yield tuple(group), some


class NearAnyAge(Near):
    any_age = True


class Tied(Evaluator):
    """The reference, with rows that tie exactly kept together, however old they are. SQL says the same."""

    def arrange(self, frames, order, oldest=False):
        return super().arrange(frames, order)


# Checking one case

OUT_OF_STEPS = "skipped because the reference ran out of steps, so there was nothing to compare with"


class Different(Exception):
    """Two answers that should be the same aren't. `kind` tells apart the problems that one line can raise."""
    def __init__(self, message, kind=None):
        super().__init__(message)
        self.kind = kind


@dataclass
class Asked:
    code: str | None
    answer: object = None
    changed: int = 0
    dump: dict | None = None
    blockers: list | None = None


TOO_BIG = Value(BOOLEAN, 0, "", "boolean", None)      # An extra column: whether a row needs a walk whose total an int can't hold


class EarlyStops(Near):
    """The reference, but `cheapest` only refuses a total that's too big if a program has to look at that pair. A program doesn't
    have to if `where` drops the pair, or if the limit is full before it (cost-overflow). Groups, totals and repeats need every
    pair that `where` keeps, even one that isn't in the answer. Everything else can still be refused."""
    any_total = True

    def value(self, node, frame):
        if node is not TOO_BIG:
            return super().value(node, frame)
        return sum(self.stored(link)[self.cost] for link in frame.rows[0].values["edges"]) > INT_MOST

    def routes(self, source):
        if self.found is None:
            self.found = super().routes(source)
        return self.found

    def read(self, plan):
        self.found = None       # A read only looks for its routes once, however many times it goes over them.
        if not isinstance(plan.source, Routes) or plan.source.kind != "cheapest":
            return super().read(plan)
        self.cost, whole = plan.source.cost, replace(plan, columns=(*plan.columns, TOO_BIG), limit=None, offset=0)
        if plan.total or plan.distinct:
            pairs = super().read(replace(whole, total=False, group=(), having=None, columns=(TOO_BIG,), distinct=False, order=()))
            if plan.limit != 0 and any(big for big, in pairs.rows.first()):
                self.refuse(plan)
            return super().read(plan)
        ranked = super().read(whole).rows
        if unsettled(ranked):
            if any(row[-1] for row in ranked.first()):
                raise Skip("scores are too close to say which pairs come before the limit")
            return super().read(plan)
        ties = [members for members, _ in ranked.groups]
        end = sum(map(len, ties)) if plan.limit is None else plan.limit and plan.offset + plan.limit
        at, reached = 0, []
        for tie in ties:
            take, fits = min(len(tie), end - at), [row[:-1] for row in tie if not row[-1]]
            if take <= 0:
                break
            if take > len(fits):
                self.refuse(plan)
            reached.append(fits)
            at += len(tie)
        return Answer(plan.headings, tuple(map(near_type, plan.columns)), cut(reached, plan.limit, plan.offset))

    def refuse(self, plan):
        raise Refused("number_overflow", "The lowest total of a pair is too big for an int.", plan.source.at)


class Checks:
    steps, more_steps = 30_000, 300_000     # how much work the reference can do for a request, and for a second try or a closer look

    def __init__(self, against, keep=False, timeout=20, codes=None):
        self.against, self.loaded, self.known = against, None, known_codes()
        self.codes = codes if isinstance(codes, Codes) else Codes(codes)
        self.engine = SQLite() if against == "sqlite" else Postgres(keep) if against == "postgres" else None
        self.program = Program(against, timeout) if against and not self.engine else None
        self.notes, self.missed = Counter(), set()      # what wasn't checked, in all the answers that agreed and in this one

    def close(self):
        (self.engine or self.program or types.SimpleNamespace(close=lambda: None)).close()

    def ask(self, case, text=None, rows=None, evaluator=Near, steps=None):
        db = Database(steps or self.steps)
        db.evaluator = evaluator
        db.open(case.schema, rows or case.rows)
        before = db.dump()
        try:
            answer, changed = db.ask(text or case.text, case.params)
        except Refused as error:
            if db.dump() != before:
                raise Different(f"It was refused with {error.code}, and the data still changed.", error.code) from None
            return Asked(error.code, dump=before, blockers=error.blockers)
        except (Different, Skip):
            raise
        except Exception as error:      # Nothing a request says should ever get this far.
            raise Different(f"The reference broke: {error!r}", type(error)) from None
        return Asked(None, answer, changed, db.dump())

    def work_out(self, case, **how):
        """What the reference gives, with more steps if the first ones run out. Most requests need few, so a run is quick."""
        asked = self.ask(case, **how)
        return self.ask(case, steps=self.more_steps, **how) if asked.code == "work_limit" else asked

    def check(self, case):
        """Runs every comparison. Gives what happened, for the counts, or raises Different."""
        self.missed = set()
        try:
            asked = self.work_out(case)
            self.shuffled(case, asked)
            for s in case.request:
                if isinstance(s, t.Select) and s.where:
                    self.split(case, s)
            if self.program:
                found = self.compare_program(case, asked)
            elif self.engine:
                found = self.compare_sql(case, asked)
            else:
                found = OUT_OF_STEPS if asked.code == "work_limit" else "refused" if asked.code else "agreed"
        except Skip as why:
            return f"skipped because {why}"
        if asked.answer and unsettled(asked.answer.rows):
            self.missed.add("had rows with scores only just apart, so more than one order was right")
        self.notes.update(self.missed if found == "agreed" else ())
        return found

    def any_age(self, case, asked):
        """What was asked, with rows that tie in any order. Only `search.md` says that the oldest comes first."""
        searches = any(isinstance(x, t.Call) and x.name in t.SEARCH for x in nodes(case.request))
        return self.work_out(case, evaluator=NearAnyAge) if searches else asked

    def shuffled(self, case, asked):
        """The order rows are stored in changes nothing that has a fixed order."""
        rng = random.Random(len(case.text))
        again = self.work_out(case, rows={k: rng.sample(v, len(v)) for k, v in case.rows.items()})
        asked = self.any_age(case, asked)       # Oldest first means something else now.
        if "work_limit" in (asked.code, again.code):
            self.missed.add("weren't asked again with their rows stored in another order, because the reference ran out of steps")
            return
        if bool(asked.code) != bool(again.code):
            raise Different(f"With its rows stored in another order it gives {again.code or 'an answer'}, not {asked.code or 'an answer'}.",
                            (asked.code, again.code))
        if asked.answer:
            wrong = difference(columns(asked.answer), loose(asked.answer), said_exactly(again.answer))
            if wrong:
                raise Different(f"With its rows stored in another order the answer changes. {wrong}", wrong.kind)
        if saved(asked.dump, case.floats) != saved(again.dump, case.floats):
            raise Different("With its rows stored in another order it saves something else.")

    def split(self, case, s):
        """where c, where not c, and where c is null split the rows exactly once."""
        what = t.Column(name("id"), "id", 0) if s.source.kind == "table" else t.Column(name("hops"), "hops", 0)
        base = t.Select(0, 0, False, (what,), s.source, s.alias, 0, None, (), None, (), None, None)
        found = []
        for where in (None, s.where, t.Not(0, 0, s.where), t.IsNull(0, 0, s.where, True)):
            asked = self.work_out(replace(case, request=(replace(base, where=where),)))
            if asked.code:
                self.missed.add("didn't have their where split in three, because some of that is refused by itself")
                return
            found.append(Counter(row[0] for row in asked.answer.rows.first()))
        if found[0] != found[1] + found[2] + found[3]:
            raise Different(f"where, where not and where … is null should split the rows. All {found[0].total()} rows became "
                            f"{found[1].total()}, {found[2].total()} and {found[3].total()}.")

    def compare_program(self, case, asked):
        try:
            refused = self.program.open(case.schema, case.rows)
            if refused:
                raise Different(f"The program refused the data: {json.dumps(refused)}", refused["error"].get("code"))
            got = self.program.ask(case.text, case.params)
            dump = self.program.dump()
        except Trouble as error:
            why = str(error).splitlines()[0]
            raise Different(why, why.split()[:4]) from None      # It starts again for the next case.
        said = json.dumps(got, ensure_ascii=False)[:600]
        error = got.get("error") if isinstance(got.get("error"), dict) else {}
        code = str(error.get("code")) if "error" in got else None
        if not code and asked.code in ("number_overflow", "work_limit"):
            asked = self.ask(case, evaluator=EarlyStops, steps=self.more_steps)       # It might not have to look at what's too big.
            if asked.code == "work_limit":
                return "skipped because the reference ran out of steps, so it can't tell if the program's answer is right"
        if code == "not_built":
            return "skipped because the program hasn't built it"
        meanings = self.codes.meanings(code) if code else ()
        if set(meanings) - self.known:
            raise Different(f"{code!r} isn't one of the codes in format.md. If it's the program's own name for one, translate it "
                            "with --codes.", code)
        if asked.code == "work_limit" and set(meanings) - STATIC:
            return OUT_OF_STEPS     # A better engine can get far enough to find something wrong with a row.
        needs_list = len(meanings) > 1
        if needs_list and "delete_blocked" in meanings and asked.code != "delete_blocked":   # Then what's in the way says if it means that one.
            meanings = ("delete_blocked",) if error.get("blockers") else tuple(m for m in meanings if m != "delete_blocked")
        same = asked.code in meanings if code else asked.code is None
        other = set(meanings) - STATIC      # A request can break two rules once it runs, and these are the ones it could be.
        another = bool(code and asked.code and not same and asked.code not in STATIC and other)
        if not same and not another:
            raise Different(f"The reference gives {asked.code or show_answer(asked.answer)}, and the program gives {said}", (asked.code, code))
        if another and other == {"delete_blocked"} and not blockers_fit(error.get("blockers")):
            raise Different(f"The rows in the way aren't listed the way format.md shows. The program gives {said}")
        if not another and in_the_way(error.get("blockers")) != in_the_way(asked.blockers):
            raise Different(f"The rows in the way should be {json.dumps(asked.blockers)}, and the program gives {said}")
        if saved(dump, case.floats) != saved(asked.dump, case.floats):
            raise Different("The program was refused and still saved something." if asked.code else "The program saved something else.",
                            asked.code is None)
        if asked.code:
            if another:
                return "refused for another reason" + (f", with {code}, which --codes gives several meanings" if needs_list else "")
            return "refused" if not needs_list or code == asked.code else f"refused with {code}, which --codes also lets mean {asked.code}"
        if asked.answer is None and {"columns", "rows"} & set(got):
            raise Different(f"The last statement was a change, and the program gave columns: {said}")
        wrong = asked.answer and difference(columns(asked.answer), loose(asked.answer), got)
        wrong = wrong or asked.answer and out_of_order(case, asked.answer, got["rows"])
        if wrong:
            raise Different(f"{wrong} The program gives {said}", wrong.kind)
        if type(got.get("changed")) is not int or got["changed"] != asked.changed:
            raise Different(f"The reference changed {asked.changed} rows, and the program gives {said}")
        return "agreed"

    def compare_sql(self, case, asked):
        if asked.code == "work_limit":
            return OUT_OF_STEPS
        if asked.code not in (None, "not_one"):
            return "refused"
        floats = [v for table in case.rows.values() for row in table for v in row.values() if isinstance(v, float)]
        big = any(isinstance(row.get("toll"), str) for table in case.rows.values() for row in table)
        model = tables_from(case.schema)
        try:
            query = translate(case.text, case.params, model, self.against,
                              even_floats=all(v * 1024 == int(v * 1024) if abs(v) < 1e9 else False for v in floats), big_costs=big)
        except Skip as why:
            return f"skipped because {why}"
        except Disagree as error:
            if asked.code:
                return "refused"
            raise Different(str(error), raised_at(error)) from None
        try:
            data = (case.schema, json.dumps(case.rows))
            if data != self.loaded:
                self.engine.forget(self.loaded)
                self.loaded = data
            self.engine.load(data, model, case.rows)
            self.engine.begin()
            return self.run_sql(case, asked, query)
        except SqlError as error:
            return self.sql_refused(str(error))
        finally:
            self.engine.end()

    def run_sql(self, case, asked, query):
        counts = [int(self.engine.run(sql)[0][0]) for sql in query.ones]
        if asked.code:
            if not query.late and counts and all(n == 1 for n in counts):
                raise Different("The reference says a one(…) didn't find exactly one row, and SQL says each of them did.")
            return "refused"
        if any(n != 1 for n in counts):
            raise Different(f"SQL says a one(…) finds {next(n for n in counts if n != 1)} rows, and the reference let it through.")
        ours = tuple(exact_type(str(k)) for k in asked.answer.types)
        if ours != query.types:
            raise Different(f"The reference says the types are {', '.join(ours)}, and they should be {', '.join(query.types)}.")
        rows = [[decode(k, v) for k, v in zip(ours, r)] for r in self.engine.run(query.sql)]
        aged, asked = asked, self.any_age(case, asked)      # SQL has no such rule. `ties_differ` makes sure that they do tie.
        wrong = difference(columns(asked.answer), loose(asked.answer), {"columns": [[h, k] for (h, _), k in zip(columns(asked.answer), ours)], "rows": rows})
        wrong = wrong or out_of_order(case, asked.answer, rows) or self.ties_differ(case, query)
        if wrong:
            raise Different(f"{self.engine.name} gives another answer. Taking the reference's as expected: {wrong}\n"
                            f"{self.engine.name} gives {json.dumps(rows, ensure_ascii=False)[:600]}", getattr(wrong, "kind", "ties"))
        if asked is not aged and self.work_out(case, evaluator=Evaluator).answer.rows != self.work_out(case, evaluator=Tied).answer.rows:
            self.missed.add("had tied rows that should come oldest first, which SQL has no rule about")
        return "agreed"

    def ties_differ(self, case, query):
        """Which rows tie, without the limit. Claiming a tie that isn't there would let any order pass."""
        whole = self.work_out(replace(case, request=(replace(case.request[0], limit=None, offset=None),)), evaluator=Tied)
        if whole.code:
            self.missed.add("didn't have their ties counted, because they're refused without a limit")
            return None
        ours, theirs = [take for _, take in whole.answer.rows.groups], [int(n) for n, in self.engine.run(query.ties)]
        return ours != theirs and f"Without its limit, the reference has ties of {ours} rows, and there should be {theirs}."

    def sql_refused(self, why):
        """SQL sometimes works out things Hemolith doesn't need, and then fails on them."""
        for part, reason in {"integer overflow": "SQLite can't pass the end of an int on the way to a total",
                             "out of range": "Postgres worked out something it didn't need, and it was too big",
                             "division by zero": "Postgres worked out something it didn't need, and divided by zero",
                             "more than one row returned": "Postgres looked up a one(…) it didn't need",
                             "overflow": "the numbers are too big for numeric(80, 28)", "NUL": "Postgres can't hold a NUL",
                             "can't hold": "Postgres can't hold a NUL", "\\u0000": "Postgres can't hold a NUL"}.items():
            if part in why:
                return f"skipped because {reason}"
        raise Different(f"{self.engine.name} refused the SQL, so to_sql.py needs a look: {why}",
                        re.sub(r"\"[^\"]*\"|'[^']*'|\d+", "", why).split()[:5])


def out_of_order(case, answer, rows):
    """Whether an answer sorts by one of its own floats, and that float goes the wrong way. The numbers don't have to be the
    reference's, but they have to be in order."""
    (key, down), *_ = case.request[-1].order or ((None, False),)
    if isinstance(key, t.Name) and key.name in answer.headings and answer.types[at := answer.headings.index(key.name)].name.startswith("float"):
        places = [(row[at] is None, (row[at] or 0) * (-1 if down else 1)) for row in rows]
        if places != sorted(places):
            return Difference(f"It's sorted by {key.name!r}, and the numbers it gives for that aren't in order.", lambda: "another order")


def unsettled(value):
    """Whether scores that are only just apart leave more than one right order anywhere in some rows."""
    if isinstance(value, Ranked):
        return any(isinstance(members, Unsettled) or unsettled(members) for members, _ in value.groups)
    return isinstance(value, (list, tuple)) and any(map(unsettled, value))


def columns(answer):
    return [(h, str(k)) for h, k in zip(answer.headings, answer.types)]


def said_exactly(answer):
    """A reply the way a program gives it, without the notes about which floats only have to be close."""
    found = reply(answer, 0)
    return {**found, "columns": [[h, exact_type(k)] for h, k in found["columns"]]}


def loose(answer):
    """The reference's rows with their ties, ready to compare."""
    def cell(value, kind):
        if not isinstance(value, Ranked):
            return to_json(value, kind)
        one = len(kind.items) == 1
        return Loose(tuple((like(members, (cell(m, kind.items[0]) if one else [cell(v, k) for v, k in zip(m, kind.items)] for m in members)), take)
                           for members, take in value.groups))

    def like(members, made):
        return Unsettled(made, members.orders) if isinstance(members, Unsettled) else tuple(made)
    return Loose(tuple((like(members, ([cell(v, k) for v, k in zip(row, answer.types)] for row in members)), take)
                       for members, take in answer.rows.groups))


def show_answer(answer):
    return json.dumps(reply(answer, 0), ensure_ascii=False)[:600] if answer else "no error"


def blockers_fit(blockers):
    return (isinstance(blockers, list) and bool(blockers)
            and all(isinstance(b, dict) and set(b) == {"table", "field", "count"} and isinstance(b["table"], str)
                    and isinstance(b["field"], str) and type(b["count"]) is int and b["count"] > 0 for b in blockers))


def in_the_way(blockers):
    """The rows that block a delete, whatever order they and their names come in. Anything but a list matches nothing."""
    blockers = [] if blockers is None else blockers
    return sorted(repr(key("", b)) for b in blockers) if isinstance(blockers, list) else "not a list"


def saved(dump, floats):
    """What a dump holds, whatever order its rows come in. Only a float or a vector field can say 5 or 5.0."""
    def one(table, row):
        if not isinstance(row, dict):
            return repr(key("", row))
        kinds = {name: "" if (table, name) not in floats else "list(float)" if isinstance(v, list) else "float" for name, v in row.items()}
        return repr(sorted((name, key(kinds[name], value)) for name, value in row.items()))
    return {name: sorted(one(name, row) for row in rows) if isinstance(rows, list) else rows for name, rows in dump.items()}


# Making a failure smaller

def smaller(tree, top=True):
    """Trees with one thing cut out, or with an expression replaced by part of itself."""
    if isinstance(tree, tuple):
        parts = {dataclasses.is_dataclass(x) or type(x) for x in tree}
        for i in range(len(tree) if len(parts) == 1 else 0):    # A pair such as a sign and its value stays whole.
            yield tree[:i] + tree[i + 1:]
        for i, x in enumerate(tree):
            for y in smaller(x, False):
                yield tree[:i] + (y,) + tree[i + 1:]
    elif dataclasses.is_dataclass(tree):
        if isinstance(tree, (t.Logic, t.Arithmetic, t.Not, t.Negative, t.Compare, t.IsNull, t.Call, t.Dot)):
            for x in nodes(tree):
                if x is not tree and not isinstance(x, (t.Small, t.Star)):
                    yield x
        if isinstance(tree, t.Logic) and len(tree.parts) < 2:
            return
        for f in dataclasses.fields(tree):
            value = getattr(tree, f.name)
            if f.name in ("where", "having", "limit", "offset", "alias", "default", "inverse", "on_delete") and value is not None \
                    and not (f.name == "where" and isinstance(tree, (t.Update, t.Delete))):
                yield replace(tree, **{f.name: None})
            if f.name in ("distinct", "unique", "one") and value:
                yield replace(tree, **{f.name: False})
            if f.name != "details" and (isinstance(value, tuple) or dataclasses.is_dataclass(value)):
                for y in smaller(value, False):
                    yield replace(tree, **{f.name: y})


def without_id(request):
    """How many rows it adds without saying their ID. The reference makes those up, so two runs save something else."""
    return sum(isinstance(s, t.Insert) and all(word != "id" for word, *_ in s.sets) for s in request)


def smaller_cases(case):
    for request in smaller(case.request):
        if request and without_id(request) <= without_id(case.request):
            yield replace(case, request=request)
    for i, table in enumerate(case.tables):     # Taking a table away takes its rows, and an index has none.
        gone = table.table if isinstance(table, t.Create) else None
        yield replace(case, tables=case.tables[:i] + case.tables[i + 1:], rows={k: v for k, v in case.rows.items() if k != gone})
    for name, rows in case.rows.items():
        for i in range(len(rows)):
            yield replace(case, rows=case.rows | {name: rows[:i] + rows[i + 1:]})
    for i, table in enumerate(case.tables):
        for new in smaller(table):
            if not isinstance(new, type(table)) or not getattr(new, "fields", True):
                continue
            rows = case.rows
            if isinstance(new, t.Create):
                kept = {f.name for f in new.fields} | {"id"}
                rows = rows | {table.table: [{k: v for k, v in row.items() if k in kept} for row in rows[table.table]]}
            yield replace(case, tables=case.tables[:i] + (new,) + case.tables[i + 1:], rows=rows)
    for name, rows in case.rows.items():
        for i, row in enumerate(rows):
            for f, v in row.items():
                if f != "id" and v not in (None, 0, 1, "A"):
                    for simple in (None, 0, 1, "A"):
                        yield replace(case, rows=case.rows | {name: rows[:i] + [row | {f: simple}] + rows[i + 1:]})


def size(case):
    return len(case.text) + len(case.schema) + len(json.dumps(case.rows))


def raised_at(error):
    """The line that raised it. Each has its own problem to report."""
    at = error.__traceback__
    while at.tb_next:
        at = at.tb_next
    return at.tb_lineno


def kind_of(error):
    return raised_at(error), getattr(error, "kind", None)


def problem(case, checks):
    """What kind of thing the checks find wrong with a case, and how they say it. Two times None if nothing's wrong."""
    try:
        checks.check(case)
    except Different as error:
        return kind_of(error), str(error)
    except (Refused, Trouble, ValueError, KeyError, IndexError, AssertionError):
        pass        # A cut can leave something that isn't a request, or that the rows don't fit.
    return None, None


def shrink(case, checks, first=None, seconds=20, cuts=smaller_cases):
    """Keeps cutting while the checks still find the same kind of problem. Gives the smallest case it finds, and what's wrong
    with it. `first` is the kind that was found before. If that doesn't happen again, the case stays whole, with None."""
    stop, (kind, why) = time.monotonic() + seconds, problem(case, checks)
    if kind is None or first not in (None, kind):
        return case, None
    improved = True
    while improved and time.monotonic() < stop:
        improved = False
        for new in cuts(case):
            if time.monotonic() > stop:
                break
            if size(new) < size(case) and (found := problem(new, checks))[1] and found[0] == kind:
                case, why, improved = new, found[1], True
                break
    return case, why


def report(case, small, first, why, again):
    """What's wrong with the smallest request, and what was wrong with the `first` one. `why` is None if `shrink` couldn't make it
    happen again, and `again` says how to make the first request again."""
    lines = [why or first]
    if why is None:
        lines.append("This is the whole request, because the same problem didn't come back when it was asked again.")
    elif small is case:
        lines.append("This is the whole request, because it couldn't be cut down.")
    else:
        lines += ["It was cut down from this:", *(f"  {line}" for line in case.text.splitlines())]
    if why and (small is not case or why != first):
        lines += ["What was wrong the first time:", *(f"  {line}" for line in first.splitlines())]
    return "\n".join([*lines, f"To make the first request again, with its rows and parameters: {again}"])


def as_question(case, why, seed):
    """A question ready to paste. Its `why:` is empty, so the runner refuses it until someone works out the answer."""
    labels = {row["id"]: f"{name[0].lower()}{i}" for name, rows in case.rows.items() for i, row in enumerate(rows, 1)}

    def said(v):
        if isinstance(v, dict):
            return {k: said(x) for k, x in v.items()}
        if isinstance(v, list):
            return [said(x) for x in v]
        if not isinstance(v, str):
            return v
        return f"@{labels[v]}" if v in labels else f"@{v}" if v.startswith("@") else v
    used = {x.name for x in nodes(case.request) if isinstance(x, t.Param)}
    params = {k: said(v) for k, v in case.params.items() if k in used}
    lines = [f"=== Found by generate.py with seed {seed}", *(f"# {line}" for line in why.splitlines()), "why:", "--- schema", case.schema, "--- rows"]
    for name, rows in case.rows.items():
        if rows:
            fields = [k for k in rows[0] if k != "id"]
            lines.append(" ".join(["table", name, *fields]))
            lines += [f"{labels[r['id']]} {json.dumps([said(r[f]) for f in fields], ensure_ascii=False)}" for r in rows]
    lines += ["--- ask", case.text]
    if params:
        lines += ["--- params", json.dumps(params, ensure_ascii=False)]
    try:
        asked = Checks(None).ask(case)
    except Different as error:
        return "\n".join([*lines, f"# {error}"])
    lines.append("# What the reference says, which might be wrong")
    if asked.code:
        lines.append(f"--- refuse {asked.code}")
    elif asked.answer:
        found = reply(asked.answer, 0)
        lines += ["--- answer", json.dumps(dict(found["columns"]), ensure_ascii=False)]
        lines += [json.dumps([said(v) for v in row], ensure_ascii=False) for row in found["rows"]]
    else:
        lines.append(f"--- changed {asked.changed}")
    if asked.changed:
        lines += ["--- after", "# Fill in what changed."]
    return "\n".join(lines)


def joined(tree):
    """A tree without the brackets that change nothing, which is how it's read back. It doesn't use the parser's functions for
    that, so a mistake in them shows."""
    if isinstance(tree, tuple):
        return tuple(map(joined, tree))
    if not dataclasses.is_dataclass(tree):
        return tree
    tree = replace(tree, **{f.name: joined(getattr(tree, f.name)) for f in dataclasses.fields(tree)})
    if isinstance(tree, t.Logic):
        parts = []
        for part in tree.parts:
            parts += part.parts if isinstance(part, t.Logic) and part.word == tree.word else [part]
        return replace(tree, parts=tuple(parts))
    if isinstance(tree, t.Arithmetic) and isinstance(tree.first, t.Arithmetic) and binding(tree) == binding(tree.first):
        return replace(tree, first=tree.first.first, rest=tree.first.rest + tree.rest)
    return tree


def read_back(case):
    """Reading a request has to give the same tree it was written from."""
    try:
        again = replace(case, request=tuple(t.parse(case.text))).text
    except Refused as error:
        again = f"{error.code}: {error.message}"
    if again != replace(case, request=joined(case.request)).text:
        raise Different(f"The request was read as something else: {again}")


# Refusals that depend on the rows or the parameters, or that more than one mistake in a request can cause.
RUNNING = {"bad_value", "check_failed", "delete_blocked", "divide_by_zero", "id_taken", "inexact", "missing_row", "needs_value",
           "no_words", "not_one", "number_overflow", "too_many_words", "underflow", "unique_clash"}
# The rest come from a request's names and types alone. One that wasn't broken on purpose shouldn't get them, and the
# tables are far too small to reach a limit.
STATIC = known_codes() - RUNNING


def could_repeat(case):
    """Whether a sum or an average reads anything that isn't plainly a field of its own row."""
    return any(isinstance(x, t.Call) and x.name in ("sum", "avg") and not x.how
               and any(isinstance(y, (t.Dot, t.Call)) for a in x.args for y in nodes(a)) for x in nodes(case.request))


def features(case):
    """Which parts of the language a case uses."""
    found = set()
    for c in case.tables:
        if isinstance(c, t.CreateIndex):
            found.add("create text index" if c.text else "create index")
            continue
        found |= {"a check between fields" for rule, _ in c.checks if isinstance(rule, t.Compare) and rule.left != name("toll")
                  and isinstance(rule.left, t.Name)}
        found |= {f"{f.type} default" for f in c.fields if f.default}
    for s in case.request:
        found.add(type(s).__name__.lower() + (" one" if getattr(s, "one", False) else ""))
        for word in ("where", "group", "having", "order", "limit", "offset", "distinct", "alias"):
            if getattr(s, word, None):
                found.add(word)
        if isinstance(s, t.Select):
            headings = {c.heading for c in s.columns if c.value != name(c.heading)}
            found |= {"a heading inside a sort key" for k, _ in s.order if not isinstance(k, t.Name) and bare_names(k) & headings}
        if any(not isinstance(g, (t.Name, t.Dot)) for g in getattr(s, "group", ())):
            found.add("group by an expression")
        if isinstance(s, t.Select):
            found.add(f"from {s.source.kind if s.source.kind != 'table' else 'a table'}")
            ranked = {c.heading for c in s.columns if is_measured(c.value)}
            if any(not isinstance(k, t.Name) and bare_names(k) & ranked for k, _ in s.order):
                found.add("order by something made from a score or distance")
        for x in nodes(s):
            if isinstance(x, t.Call):
                found.add(f"{x.name}(… from …)" if x.small else f"{x.name}(…)")
                if x.how:
                    rows = x.small and isinstance(x.args[0], t.Star)
                    found.add("count(distinct rows …)" if rows else f"{x.name}({x.how} …)")
                if x.small and x.small.order:
                    found.add("order by in a list")
                if x.small and x.small.limit:
                    found.add("limit in a list")
            elif isinstance(x, t.Literal) and (x.kind in t.TYPED or x.kind == "number" and "e" in x.value.lower()):
                found.add(f"{x.kind} '…'" if x.kind in t.TYPED else "an exponent")
            elif isinstance(x, t.Name) and x.name in ("nodes", "edges", "first", "last"):
                found.add(x.name)
            elif isinstance(x, (t.Param, t.Dot, t.IsNull, t.Not, t.Logic, t.Arithmetic, t.Negative)):
                found.add({"Dot": "a dot", "IsNull": "is null", "Param": "$parameters"}.get(type(x).__name__, getattr(x, "word", type(x).__name__.lower())))
    return found


def main(args=None):
    parser = argparse.ArgumentParser(description="Look for two answers that differ, using random cases.")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--count", type=int, default=1000, help="how many requests to make")
    parser.add_argument("--against", metavar="WHAT", help="sqlite, postgres, or a command that runs a program. "
                        "Without it, only the checks on the reference itself run.")
    parser.add_argument("--stop-after", type=int, default=3, help="how many differences to look for")
    parser.add_argument("--codes", metavar="FILE", help="a JSON object from the program's error codes to ours (see format.md)")
    parser.add_argument("--timeout", type=float, default=20, help="seconds to wait for a program's reply")
    parser.add_argument("--keep", action="store_true", help="use the shared Postgres container, and leave it running")
    parser.add_argument("--quiet", action="store_true", help="stop at the first difference, and only say what it is")
    parser.add_argument("--reference", metavar="FOLDER", help="use the copy of the reference in here")
    options = parser.parse_args(args)
    maker = Maker(options.seed, writes=options.against not in ("sqlite", "postgres"), nul=options.against != "postgres")
    try:
        codes = Codes.read(options.codes) if options.codes else Codes()
    except BadQuestion as error:
        print(f"Can't use the codes in {options.codes}. {error}")
        return 1
    checks = Checks(options.against, options.keep, options.timeout, codes)
    outcomes, codes, used, empty, answers, found = Counter(), Counter(), Counter(), 0, 0, 0
    if options.reference:
        cap_memory()        # A mistake in it could try routes that never end.
    try:
        for n in range(options.count):
            if n % 8 == 0:
                tables, rows = maker.data()
            request = maker.request()
            spoilt = maker.chance(0.15)
            if spoilt:
                request = maker.spoil(request)
            case = Case(tables, rows, request, maker.params)
            used.update(features(case))
            try:
                if not spoilt:
                    read_back(case)
                asked = checks.work_out(case)
                if not spoilt and asked.code in STATIC - {"work_limit"} and not (asked.code == "repeats" and could_repeat(case)):
                    raise Different(f"The request follows every rule, and the reference refuses it with {asked.code}.")
                codes[asked.code] += asked.code is not None
                if asked.answer:
                    answers += 1
                    empty += not asked.answer.rows.groups
                outcomes[checks.check(case)] += 1
            except Skip as why:
                outcomes[f"skipped because {why}"] += 1
            except (Different, Trouble) as error:
                found += 1
                if options.quiet:
                    print(f"Found: {error}")
                    return 1
                outcomes["differed"] += 1
                notes = checks.notes.copy()
                small, why = shrink(case, checks, kind_of(error))
                checks.notes = notes        # The smaller cases aren't requests of their own.
                again = f"--seed {options.seed} --count {n + 1} --stop-after {options.stop_after}, and the same --against. It's the last one."
                print(as_question(small, report(case, small, str(error), why, again), options.seed) + "\n")
                if found >= options.stop_after:
                    break
    except Different as error:      # The tables and rows themselves, so there's no question to print.
        print(f"Found: {error}")
        return 1
    finally:
        cap_memory(resource.RLIM_INFINITY)      # Docker needs more than the cap to tidy up.
        try:
            checks.close()
        except Trouble as error:
            found += 1
            print(f"Found after the last request: {error}")
    if options.quiet:
        return 1 if found else 0
    print(f"{outcomes.total()} requests, {outcomes['agreed']} agreed, {outcomes['differed']} differed, {outcomes['refused']} refused")
    for why, count in outcomes.most_common():
        if why.startswith(("skipped", "refused ")):
            print(f"  {count} {why}")
    for why, count in checks.notes.most_common():
        print(f"  {count} of the ones that agreed {why}")
    print(f"{answers} gave rows or a total, and {empty} of those were empty")
    print("Refused: " + ", ".join(f"{code} {count}" for code, count in codes.most_common() if count))
    print("Used: " + ", ".join(f"{what} {count}" for what, count in used.most_common()))
    return 1 if found or not outcomes["agreed"] else 0


if __name__ == "__main__":
    sys.exit(main())
