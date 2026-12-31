"""Turns a read into SQL for SQLite or Postgres, straight from the parse tree and the tables.

It exists to catch mistakes in the evaluator, so it shares nothing with it but the parser. It works
out names and types again in its own way. It expects a request the reference has accepted.

One difference is decided: adding up no rows gives 0 here and null in SQL, so each sum says so.
"""
import dataclasses
import json
import re
from dataclasses import dataclass, field, replace
from fractions import Fraction

from .databases import columns_of, quoted
from .reference import text as t


class Skip(Exception):
    """SQL can't answer this the same way. The reason gets counted."""


class Disagree(Exception):
    """The reference accepted something that doesn't make sense by the rules here."""


@dataclass(frozen=True)
class Sql:
    """A piece of SQL and what kind of value it gives. For a row, the value is its ID."""
    code: str
    kind: str
    places: int | None = None       # for a decimal. None means as few as needed.
    choices: tuple = ()             # for an enum
    tables: tuple = ()              # for a row or an id
    items: tuple = ()               # for a list
    vector: tuple = ()              # a length and a measure
    raw: object = None              # the value of a literal or parameter that can still change type
    soft: str = ""                  # quoted, param, number or uuid
    alias: str = ""                 # for a row that's already in the from clause

    @property
    def type(self):
        if self.kind == "decimal" and self.places is not None:
            return f"decimal({self.places})"
        if self.kind == "vector":
            return f"vector({self.vector[0]})"
        return f"list({', '.join(self.items)})" if self.kind == "list" else self.kind


@dataclass(frozen=True)
class Rows:
    """A small table: what goes in the from clause, and the condition that picks its rows."""
    source: str
    where: str
    table: str
    alias: str
    order: str = ""                 # for `edges` and `nodes`, which come in travel order


@dataclass
class Scope:
    row: Sql
    name: str | None
    outer: "Scope | None"
    route: dict | None = None
    keys: list | None = None        # (meaning, Sql) for each group key, once rows are in groups
    totals: list | None = None      # collects what the inner query has to work out for totals
    headings: dict = field(default_factory=dict)
    key_columns: tuple = ()
    group_by: str = ""

    @property
    def ungrouped(self):
        """The same names, seen from inside a total, where there's one row at a time."""
        return replace(self, keys=None, totals=None, headings={})


@dataclass(frozen=True)
class Query:
    sql: str
    types: tuple
    ties: str                       # how many rows tie at each place, before any limit
    ones: tuple                     # queries that each have to count exactly 1
    late: bool                      # whether another `one` depends on the row it's in


def shape(tree):
    """A tree without its positions, so the same words in two places are equal."""
    if dataclasses.is_dataclass(tree):
        return (type(tree).__name__, *(shape(getattr(tree, f.name)) for f in dataclasses.fields(tree)
                                       if f.name not in ("at", "end")))
    return tuple(map(shape, tree)) if isinstance(tree, tuple) else tree


def without_zeros(digits):
    """Python can't read more than 4,300 digits, and it counts the zeros in front."""
    return re.sub(r"^(-?)0+(?=\d)", r"\1", digits)


class Translator:
    def __init__(self, tables, params, dialect, even_floats=False, big_costs=False):
        """`even_floats` says every float adds up exactly, so the order can't matter. `big_costs` says a route's
        total might pass the end of an int, which SQLite can't add up."""
        self.tables, self.params, self.lite = tables, params, dialect == "sqlite"
        self.even_floats, self.big_costs = even_floats, big_costs
        self.count, self.ones, self.late = 0, [], False

    def fresh(self, letter):
        self.count += 1
        return f"{letter}{self.count}"

    def pick(self, lite, postgres):
        return lite if self.lite else postgres

    def exact_only(self, sql):
        if self.lite and sql.kind == "decimal":
            raise Skip("SQLite has no exact decimals")
        return sql

    # Values

    def text(self, value):
        if "\0" in value:
            if not self.lite:
                raise Skip("Postgres can't hold a NUL")
            return f"cast(x'{value.encode().hex()}' as text)"
        return "'" + value.replace("'", "''") + "'" + self.pick("", ' collate "C"')

    def whole(self, value):
        return self.pick(f"({value})", f"'{value}'::bigint")

    def literal(self, value, kind=None, soft=""):
        """`value` is None, a bool, an int, a Fraction with its places, a float, text or other JSON."""
        if value is None:
            return Sql(self.pick("null", "null::bigint"), "null")
        if isinstance(value, bool):
            return Sql(self.pick(str(int(value)), str(value).lower()), "boolean", raw=value, soft=soft)
        if isinstance(value, int):
            return Sql(self.whole(value), "int", raw=Fraction(value), soft="number")
        if isinstance(value, float):
            return self.float(value)
        if isinstance(value, str):
            return Sql(self.text(value), "text", raw=value, soft=soft)
        return Sql(self.text(json.dumps(value)) + self.pick("", "::json"), "json", raw=value, soft=soft)

    def float(self, value):
        value += 0.0
        return Sql(self.pick(repr(value), f"'{value!r}'::float8"), "float", raw=value, soft="number")

    def number(self, digits):
        """A number written in the request, or one that travelled as text."""
        if "e" in digits.lower():
            return self.float(float(digits))
        digits = without_zeros(digits)
        whole, _, part = digits.partition(".")
        if not part:
            return self.literal(int(digits))
        return Sql(f"'{digits}'::numeric", "decimal", len(part), raw=Fraction(digits), soft="number")

    def param(self, name):
        value = self.params[name]
        if isinstance(value, dict) and set(value) == {"table", "id"} and all(isinstance(v, str) for v in value.values()):
            if value["table"] not in list(self.tables):
                raise Disagree(f"The reference took {json.dumps(value)} for a row.")
            code = self.text(f"{value['table']}/{self.an_id(value['id'])}")
            return Sql(self.pick(code, f"({code})::text"), "table_and_id", raw=value, soft="named", tables=(value["table"],))
        return self.literal(value, soft="param")

    def become(self, a, b):
        """Gives a literal or parameter the type of what it meets."""
        if a.kind == "text" and a.soft:
            if b.kind in ("date", "time", "timestamp", "bytes", "id", "enum") or b.kind == "row":
                return self.typed_text(a.raw, b)
            if a.soft == "param" and b.kind in ("int", "decimal"):
                return self.number(a.raw)
        if a.soft == "uuid" and b.kind == "row":
            return self.typed_text(a.raw, b)
        if a.soft == "named" and b.kind == "row":
            return Sql(self.text(self.an_id(a.raw["id"])), "row", tables=a.tables)
        if b.kind == "float" and a.kind in ("int", "decimal") and a.soft == "number":
            if a.raw is None:
                return replace(a, code=self.pick(f"cast({a.code} as real)", f"({a.code})::float8"), kind="float")
            return self.float(a.raw.numerator / a.raw.denominator)
        return a

    @staticmethod
    def an_id(value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value, re.ASCII | re.I):
            raise Disagree(f"The reference took {value!r} for an ID.")
        return value.lower()

    def typed_text(self, value, like):
        kind = like.kind
        if kind in ("id", "row"):
            if len(like.tables) > 1:
                raise Disagree("The reference took an ID for a row, and there's no telling which table it's in.")
            return replace(like, code=self.text(self.an_id(value)), raw=None, soft="", alias="")
        if kind == "bytes":
            return Sql(self.pick(f"x'{value}'", f"'\\x{value}'::bytea"), "bytes")
        if kind == "enum":
            return Sql(self.text(value), "enum", choices=like.choices)
        if self.lite:
            if kind in ("time", "timestamp"):
                if not re.fullmatch(r"(\d{4}-\d\d-\d\dT)?\d\d:\d\d:\d\d(\.\d*[1-9])?Z?", value):
                    raise Skip("SQLite keeps times as text, and this one is written another way")
            return Sql(self.text(value), kind)
        return Sql(f"'{value}'::{'timestamptz' if kind == 'timestamp' else kind}", kind)

    def sorting(self, a):
        """SQL whose order is the order Hemolith gives this kind of value."""
        if a.kind in ("row", "table_and_id"):
            raise Disagree(f"The reference put {a.kind} values in order.")
        if a.kind == "enum":
            cases = " ".join(f"when {self.text(c)} then {i}" for i, c in enumerate(a.choices))
            return f"(case {a.code} {cases} end)"
        if a.kind == "timestamp" and self.lite:
            return f"rtrim({a.code}, 'Z')"
        return a.code

    # Names

    def lookup(self, name, scope):
        """A row's own field first, then a row's name, from the inside out."""
        found = self.own(name, scope)
        if found is not None:
            return found
        around = scope
        while around:
            if around.name == name:
                return self.row_of(around)
            around = around.outer
        return None

    def own(self, name, scope):
        if name not in self.names(scope):
            return None
        if scope.keys is not None:
            key = self.key(self.belongs(name, scope), scope)
            if key:
                return key
        return self.dot(self.row_of(scope), name)

    def key(self, wanted, scope):
        """The group key that means the same as an expression, if there is one."""
        return next((sql for known, sql in scope.keys if known == wanted), None)

    def meaning(self, tree, scope):
        """A tree's shape, with the row each name belongs to in place of the row's own name. So `s.cost` and `cost` are the
        same, and what a row inside a function is called doesn't matter."""
        if isinstance(tree, tuple):
            return tuple(self.meaning(x, scope) for x in tree)
        if isinstance(tree, t.Name):
            return ("Heading", tree.name) if tree.name in scope.headings else self.belongs(tree.name, scope)
        if isinstance(tree, t.Dot):
            base = self.belongs(tree.base.name, scope) if isinstance(tree.base, t.Name) else self.meaning(tree.base, scope)
            return "Dot", base, tree.name
        if isinstance(tree, t.Call):
            scope, small = scope.ungrouped, None
            tree = self.counted(tree, scope)
            if tree.small:
                source = self.meaning(tree.small.source, scope)
                scope = self.within(self.rows(tree.small.source, scope), tree.small, scope)
                small = source, *(self.meaning(getattr(tree.small, x), scope) for x in ("where", "order", "limit", "offset"))
            return "Call", tree.name, tree.how, self.meaning(tree.args, scope), small
        if dataclasses.is_dataclass(tree):
            return (type(tree).__name__, *(self.meaning(getattr(tree, f.name), scope) for f in dataclasses.fields(tree)
                                           if f.name not in ("at", "end")))
        return tree

    def belongs(self, name, scope):
        """The row or field a name stands for, found in the same order as `lookup`. Rows are numbered from the outside in."""
        around, rows = scope, []
        while around:
            rows.append(around)
            around = around.outer
        if name in self.names(scope):
            return "Dot", ("Row", len(rows)), name
        return next((("Row", len(rows) - i) for i, row in enumerate(rows) if row.name == name), ("Name", name))

    def names(self, scope):
        """The names a row has itself."""
        if scope.row is None or scope.route is not None:
            return set(scope.route or ())
        table = self.tables[scope.row.tables[0]]
        return {"id", *table.fields, *table.ways}

    def row_of(self, scope):
        if scope.keys is None:
            return scope.row
        found = self.key(("Row", 1), scope)         # Only the statement's own rows are ever in groups.
        if found is None:
            raise Disagree("A column isn't the same for every row of its group, and the reference let it through.")
        return found

    def dot(self, base, name):
        if base.kind == "route":
            return self.route_field(base, name)
        if base.kind == "row" and len(base.tables) > 1 and name == "id":
            return replace(base, kind="table_and_id")
        if base.kind != "row" or len(base.tables) != 1:
            raise Disagree(f"The reference let a dot follow {base.kind}.")
        table = self.tables[base.tables[0]]
        if name in table.ways:
            return self.way(base, table, name)
        kind = ("id", (table.name,)) if name == "id" else table.fields[name]
        if base.alias:
            return self.column(base.alias, name, kind)
        inner = self.fresh("d")
        found = self.column(inner, name, kind)
        return replace(found, code=f"(select {found.code} from {quoted(table.name)} {inner} "
                                   f"where {inner}.\"id\" = {base.code})")

    def column(self, alias, name, kind):
        word, details = kind
        code = ".".join((alias, quoted(name)))
        if word == "row":
            if len(details) > 1:
                (a, _), (b, _) = columns_of(name, kind)
                return Sql(f"({alias}.\"{a}\" || '/' || {alias}.\"{b}\")", "row", tables=details)
            return Sql(code, "row", tables=details)
        if word == "id":
            return Sql(code, "id", tables=details)
        return Sql(code, word, places=details if word == "decimal" else None,
                   choices=details if word == "enum" else (), vector=details if word == "vector" else ())

    def way(self, base, table, name):
        """The rows that point back at `base`, or the ones at the other end of a two-way link."""
        other, through = table.ways[name]
        alias = self.fresh("r")
        if through:
            details = self.tables[other].fields[through][1]
            if len(details) > 1:
                (a, _), (b, _) = columns_of(through, ("row", details))
                where = f"{alias}.\"{b}\" = {base.code} and {alias}.\"{a}\" = '{table.name}'"
            else:
                where = f"{alias}.{quoted(through)} = {base.code}"
            return Rows(f"{quoted(other)} {alias}", where, other, alias)
        a, b, _ = self.tables[other].ends
        link = self.fresh("k")
        a, b = f"{link}.{quoted(a)}", f"{link}.{quoted(b)}"
        return Rows(f"{quoted(other)} {link} join {quoted(table.name)} {alias} on {alias}.\"id\" = "
                    f"case when {a} = {base.code} then {b} else {a} end",
                    f"({a} = {base.code} or {b} = {base.code})", table.name, alias)

    # Expressions

    def value(self, tree, scope):
        if scope.keys is not None:
            key = self.key(self.meaning(tree, scope), scope)
            if key:
                return key
        match tree:
            case t.Literal():
                if tree.kind in t.TYPED:
                    if tree.kind == "json":
                        return Sql(self.text(json.dumps(json.loads(tree.value))) + self.pick("", "::json"), "json")
                    if tree.kind == "uuid":
                        return Sql(self.text(self.an_id(tree.value)), "id", raw=tree.value, soft="uuid")
                    return self.typed_text(tree.value, Sql("", tree.kind))
                return self.number(tree.value) if tree.kind == "number" else self.literal(tree.value, soft="quoted")
            case t.Param():
                return self.param(tree.name)
            case t.Name():
                if tree.name in scope.headings:
                    return scope.headings[tree.name]
                return self.known(self.lookup(tree.name, scope), tree.name)
            case t.Dot():
                base = (self.known(self.lookup(tree.base.name, scope), tree.base.name) if isinstance(tree.base, t.Name)
                        else self.value(tree.base, scope))
                if isinstance(base, Rows):
                    raise Disagree("The reference let a dot follow many rows.")
                return self.dot(base, tree.name)
            case t.Negative():
                a = self.as_number(self.value(tree.value, scope))
                raw = -a.raw if a.raw is not None else None
                return replace(self.exact_only(a), code=f"(- {a.code})", raw=raw, alias="")
            case t.Arithmetic():
                return self.arithmetic(tree, scope)
            case t.Not():
                return Sql(f"(not {self.condition(tree.value, scope)})", "boolean")
            case t.Logic():
                first, used = self.start_key(tree, scope)
                said = [first.code] if first else []
                said += [self.condition(p, scope) for p in tree.parts[used:]]
                return Sql("(" + f" {tree.word} ".join(said) + ")", "boolean")
            case t.IsNull():
                a = self.exact_only(self.value(tree.value, scope))
                return Sql(f"({a.code} is {'' if tree.wanted else 'not '}null)", "boolean")
            case t.Compare():
                return self.compare(tree, scope)
            case t.Call():
                return self.call(tree, scope)
        raise Skip(f"there's no SQL for {type(tree).__name__}")

    def known(self, found, name):
        if found is None:
            raise Disagree(f"The reference found {name!r}, and there's nothing by that name.")
        return found

    def condition(self, tree, scope):
        found = self.value(tree, scope)
        if found.kind == "null":
            return self.pick("null", "null::boolean")
        if found.kind != "boolean":
            raise Disagree(f"The reference took {found.kind} for a condition.")
        return found.code

    def as_number(self, a):
        return self.number(a.raw) if a.kind == "text" and a.soft == "param" else a

    def start_key(self, tree, scope):
        """The longest group key that starts a longer sum, or a longer run of `and` or `or`, and how many parts it takes.
        A key's own parts might vary in the group, so this has to come first."""
        if not scope.keys:
            return None, 0
        *kind, parts = self.meaning(tree, scope)
        found = [(sql, len(known[-1])) for known, sql in scope.keys if [*known[:-1]] == kind and known[-1] == parts[:len(known[-1])]]
        return max(found, key=lambda x: x[1], default=(None, 0))

    def arithmetic(self, tree, scope):
        first, used = self.start_key(tree, scope)
        rest = tree.rest[used:]
        values = [first or self.value(tree.first, scope), *(self.value(n, scope) for _, n in rest)]
        if any(v.kind == "float" for v in values):
            values = [self.become(v, Sql("", "float")) for v in values]
        values = [self.as_number(v) for v in values]
        result = values[0]
        for (sign, _), right in zip(rest, values[1:]):
            result = self.sum(sign, result, right)
        return result

    def sum(self, sign, a, b):
        soft = "number" if a.soft == b.soft == "number" else ""
        if "float" in (a.kind, b.kind):
            if not {a.kind, b.kind} <= {"float", "null"}:
                raise Disagree("The reference mixed a float with an exact number.")
            if sign == "/" and self.lite:
                return Sql(f"({a.code} / {b.code})", "float")
            return Sql(f"({self.float_null(a)} {sign} {self.float_null(b)})", "float")
        if a.kind == b.kind == "null":
            return a
        if sign == "/":
            if self.lite:
                raise Skip("SQLite has no exact decimals")
            # Postgres keeps at least as many places as the left side has, so 28 is enough to be exact.
            return Sql(f"(({a.code})::numeric(80, 28) / ({b.code})::numeric)", "decimal", None, soft=soft)
        self.exact_only(a)
        self.exact_only(b)
        kinds = [x for x in (a, b) if x.kind != "null"]
        places = [0 if x.kind == "int" else x.places for x in kinds]
        code = f"({a.code} {sign} {b.code})"
        if all(x.kind == "int" for x in kinds):
            return Sql(code, "int", soft=soft)
        if None in places:
            return Sql(code, "decimal", None, soft=soft)
        return Sql(code, "decimal", sum(places) if sign == "*" else max(places), soft=soft)

    def float_null(self, a):
        return self.pick("null", "null::float8") if a.kind == "null" else a.code

    def compare(self, tree, scope):
        a, b = self.value(tree.left, scope), self.value(tree.right, scope)
        a, b = self.become(a, b), self.become(b, a)
        if "null" in (a.kind, b.kind):
            return Sql(self.pick("null", "null::boolean"), "boolean")
        if a.kind != b.kind and {a.kind, b.kind} not in ({"int", "decimal"}, {"id", "table_and_id"}):
            raise Disagree(f"The reference compared {a.kind} with {b.kind}.")
        if a.soft == b.soft == "named":
            raise Disagree("The reference compared two parameters that say a row, and neither says which kind it needs.")
        if a.tables and b.tables and not set(a.tables) & set(b.tables):
            raise Disagree(f"The reference compared a row of {a.tables} with one of {b.tables}.")
        self.exact_only(a)
        self.exact_only(b)
        sign = "<>" if tree.sign == "!=" else tree.sign
        if a.kind == "row" or "table_and_id" in (a.kind, b.kind):
            if tree.sign not in ("=", "!="):
                raise Disagree("The reference put rows in order.")
            if not a.tables or not b.tables:
                raise Disagree("The reference compared a row with an ID, and there's no telling which table it's in.")
            return Sql(f"({self.row_code(a, b)} {sign} {self.row_code(b, a)})", "boolean")
        if tree.sign in ("=", "!="):
            return Sql(f"({a.code} {sign} {b.code})", "boolean")
        return Sql(f"({self.sorting(a)} {sign} {self.sorting(b)})", "boolean")

    def row_code(self, a, b):
        """An ID, with its table in front if either side has that. Two IDs from one table can do without."""
        def says(x):
            return x.kind == "table_and_id" or len(x.tables) > 1
        return f"('{a.tables[0]}/' || {a.code})" if says(b) and not says(a) else a.code

    # Functions

    def call(self, tree, scope):
        if tree.name == "distance":
            return self.distance(tree, scope)
        if tree.name in t.SEARCH:
            raise Skip("SQL doesn't split text into words the same way")
        tree = self.counted(tree, scope)
        return self.local(tree, scope, self.rows(tree.small.source, scope)) if tree.small else self.total(tree, scope)

    def counted(self, tree, scope):
        """`count(kids)` as `count(* from kids)`, if kids is a small table. Anything else stays as it is."""
        if tree.name == "count" and tree.small is None and isinstance(tree.args[0], (t.Name, t.Dot)):
            if self.rows(tree.args[0], scope.ungrouped, quiet=True):
                return replace(tree, args=(t.Star(0, 0),), small=t.Small(0, 0, tree.args[0]))
        return tree

    def distance(self, tree, scope):
        """A vector is kept as JSON text, so this takes its numbers out and does the sum with them."""
        field = self.value(tree.args[0], replace(scope, headings={}))
        if field.kind != "vector":
            raise Disagree(f"The reference measured the distance from {field.kind}.")
        length, measure = field.vector
        near = self.params[tree.args[1].name] if isinstance(tree.args[1], t.Param) else tree.args[1].value
        near = [repr(float(v)) for v in (json.loads(near) if isinstance(near, str) else near)]
        if len(near) != length:
            raise Disagree("The reference measured the distance between vectors of different lengths.")
        a = [self.pick(f"json_extract({field.code}, '$[{i}]')", f"(({field.code})::json->>{i})::float8") for i in range(length)]
        b = [self.pick(f"({v})", f"'{v}'::float8") for v in near]

        def dot(x, y):
            return "(" + " + ".join(f"{i} * {j}" for i, j in zip(x, y)) + ")"
        if measure == "euclidean":
            apart = [f"({i} - {j})" for i, j in zip(a, b)]
            return Sql(f"sqrt({dot(apart, apart)})", "float")
        if measure == "dot":
            return Sql(f"(0.0 - {dot(a, b)})", "float")
        plain = f"(1.0 - {dot(a, b)} / sqrt({dot(a, a)} * {dot(b, b)}))"
        return Sql(f"(case when {plain} < 0 then 0.0 when {plain} > 2 then 2.0 else {plain} end)", "float")

    def rows(self, tree, scope, quiet=False):
        found = None
        if isinstance(tree, t.Name):
            found = self.lookup_rows(tree.name, scope)
            if found is None and tree.name in self.tables:
                alias = self.fresh("r")
                return Rows(f"{quoted(tree.name)} {alias}", "", tree.name, alias)
        elif isinstance(tree, t.Dot):
            found = self.value(tree, scope)
        if isinstance(found, Rows):
            return found
        if quiet:
            return None
        raise Disagree("The reference found a small table where there isn't one.")

    def lookup_rows(self, name, scope):
        if scope.keys is not None and scope.route is None and scope.row is not None:
            # In a group, a field that varies is a mistake, but a table of the same name isn't.
            if name not in self.names(scope):
                return None
        return self.lookup(name, scope)

    def within(self, rows, small, scope):
        """Where names are read inside a function over a small table."""
        return Scope(Sql(f"{rows.alias}.\"id\"", "row", tables=(rows.table,), alias=rows.alias), small.alias, scope)

    def local(self, tree, scope, rows):
        small, inner = tree.small, self.within(rows, tree.small, scope)
        where = [rows.where] if rows.where else []
        if small.where:
            where.append(self.condition(small.where, inner))
        source = f"from {rows.source}" + (f" where {' and '.join(where)}" if where else "")
        if tree.name == "exists":
            return Sql(f"exists (select 1 {source})", "boolean")
        if tree.name == "one":
            if self.mentions_outside(tree, scope):
                self.late = True
            else:
                self.ones.append(f"select count(*) {source}")
            return Sql(f"(select {inner.row.code} {source})", "row", tables=(rows.table,))
        if tree.name == "list":
            return self.list(tree, inner, rows, source)
        if isinstance(tree.args[0], t.Star):
            what = f"distinct {inner.row.code}" if tree.how else "*"
            return Sql(f"(select count({what}) {source})", "int")
        arg = self.value(tree.args[0], inner)
        if tree.name in ("sum", "avg"):
            arg = self.as_number(arg)
        # What's added gets its own query. When it only uses the row outside, SQL would add up the outer rows instead.
        found = self.adding(tree.name, tree.how, replace(arg, code="x.a", alias=""))
        return replace(found, code=f"(select {found.code} from (select {arg.code} as a {source}) x)")

    def mentions_outside(self, tree, scope):
        """Whether a `one` uses a row around it, found by looking at the words alone."""
        names, around = set(), scope
        while around:
            names.add(around.name)
            around = around.outer
        source = tree.small.source
        while isinstance(source, t.Dot):
            source = source.base
        first = source.name if isinstance(source, t.Name) else None
        return first in self.names(scope) or bool(self.words(tree) & (names - {None}))

    def bare_names(self, tree):
        """The names in `order by` that could be headings. Inside a function or before a dot, they can't be."""
        if isinstance(tree, t.Name):
            return {tree.name}
        if isinstance(tree, t.Call) or isinstance(tree, t.Dot) and isinstance(tree.base, t.Name):
            return set()
        if dataclasses.is_dataclass(tree):
            return set().union(*(self.bare_names(getattr(tree, f.name)) for f in dataclasses.fields(tree)))
        return set().union(*map(self.bare_names, tree)) if isinstance(tree, tuple) else set()

    def words(self, tree):
        if isinstance(tree, t.Name):
            return {tree.name}
        if dataclasses.is_dataclass(tree):
            return set().union(*(self.words(getattr(tree, f.name)) for f in dataclasses.fields(tree)))
        return set().union(*map(self.words, tree)) if isinstance(tree, tuple) else set()

    def adding(self, name, how, arg):
        """The SQL for one total. `arg` has to be plain SQL over the rows being added."""
        self.exact_only(arg)
        if name == "count":
            return Sql(f"count({'distinct ' if how == 'distinct' else ''}{arg.code})", "int")
        if name in ("sum", "avg") and arg.kind == "float" and not self.even_floats:
            raise Skip("SQL rounds a total of floats at every step")
        if name == "sum":
            zero = "0.0" if arg.kind == "float" else "0"
            return replace(arg, code=f"case when count(*) = 0 then {zero} else sum({arg.code}) end", soft="", raw=None)
        if name == "avg":
            if arg.kind == "float":
                return Sql(f"avg({arg.code})", "float")
            if self.lite:
                raise Skip("SQLite has no exact decimals")
            return Sql(f"(sum({arg.code})::numeric(80, 28) / nullif(count({arg.code}), 0))", "decimal", None)
        code = f"{name}({self.sorting(arg)})"
        if arg.kind == "boolean" and not self.lite:
            code = f"{'bool_and' if name == 'min' else 'bool_or'}({arg.code})"
        elif arg.kind == "enum":
            cases = " ".join(f"when {i} then {self.text(c)}" for i, c in enumerate(arg.choices))
            code = f"(case {code} {cases} end)"
        elif arg.kind == "timestamp" and self.lite:
            code = f"({code} || 'Z')"
        return replace(arg, code=code, soft="", raw=None, alias="")

    def total(self, tree, scope):
        """A total over the statement's rows. The inner query works out what's added, and this adds it."""
        if scope.totals is None:
            raise Disagree("The reference let a total stand where there's nothing to add up.")
        if isinstance(tree.args[0], t.Star):
            return Sql("count(*)", "int")
        arg = self.value(tree.args[0], scope.ungrouped)
        if tree.name in ("sum", "avg"):
            arg = self.as_number(arg)
        name = f"a{len(scope.totals) + 1}"
        scope.totals.append(f"{arg.code} as {name}")
        return self.adding(tree.name, tree.how, replace(arg, code=f"g.{name}", alias=""))

    def in_json(self, a):
        """A value as it goes into a JSON array."""
        if a.kind == "float" and self.lite and not self.even_floats:
            raise Skip("SQLite writes floats in JSON with too few digits")
        if a.kind == "bytes" and self.lite:
            return f"lower(hex({a.code}))" if a.code == "null" else f"case when {a.code} is null then null else lower(hex({a.code})) end"
        if a.kind in ("json", "list", "vector") and self.lite:
            return f"json({a.code})"
        if a.kind == "vector":
            return f"({a.code})::json"
        return self.pick("null", "null::json") if a.kind == "null" else a.code

    def list(self, tree, scope, rows, source):
        small = tree.small
        values = [self.value(a, scope) for a in tree.args]
        for v in values:
            self.exact_only(v)
        columns = [f"{self.in_json(v) if not tree.how else v.code} as v{i}" for i, v in enumerate(values, 1)]
        order = []
        for i, (key, down) in enumerate(small.order, 1):
            if tree.how:
                at = [shape(a) for a in tree.args].index(shape(key)) + 1
                order.append((replace(values[at - 1], code=f"x.v{at}", alias=""), down))
            else:
                found = self.exact_only(self.value(key, scope))
                columns.append(f"{self.sorting(found)} as o{i}")
                order.append((Sql(f"x.o{i}", "text"), down))
        if rows.order and not small.order:
            if tree.how:
                raise Skip("SQL loses the travel order when it drops repeats")
            columns.append(f"{rows.order} as o1")
            order.append((Sql("x.o1", "int"), False))
        ordering = ", ".join(self.ordering(a, down) for a, down in order)
        inner = f"select {'distinct ' if tree.how else ''}{', '.join(columns)} {source}"
        if small.limit or small.offset:
            inner = f"select * from ({inner}) x" + (f" order by {ordering}" if ordering else "") + self.page(small)
        codes = [f"x.v{i}" for i in range(1, len(values) + 1)]
        if tree.how or self.lite:
            # Through a subquery, SQLite forgets that text is JSON.
            codes = [self.in_json(replace(v, code=c)) if tree.how or v.kind in ("json", "list", "vector") else c
                     for v, c in zip(values, codes)]
        item = codes[0] if len(codes) == 1 else f"{self.pick('json_array', 'json_build_array')}({', '.join(codes)})"
        ordering = f" order by {ordering}" if ordering else ""
        made = f"{self.pick('json_group_array', 'json_agg')}({item}{ordering})"
        if not self.lite:
            made = f"coalesce({made}, '[]')"
        return Sql(f"(select {made} from ({inner}) x)", "list", items=tuple(v.type for v in values))

    def ordering(self, a, down):
        """Missing values go last in both directions."""
        return f"({a.code} is null), {self.sorting(a)}{' desc' if down else ''}"

    def page(self, tree):
        limit = self.count_of(tree.limit) if tree.limit else None
        offset = self.count_of(tree.offset) if tree.offset else None
        if limit is None and offset is None:
            return ""
        if limit is None:
            return self.pick(" limit -1", "") + f" offset {offset}"
        return f" limit {limit}" + (f" offset {offset}" if offset is not None else "")

    def count_of(self, tree):
        value = tree.value if isinstance(tree, t.Literal) else self.params[tree.name]
        return int(without_zeros(value)) if isinstance(value, str) else value

    # Graph sources, as a recursive query that carries each route as text

    ROUTE = ("start", "end", "hops", "nodes", "edges", "first", "last")

    def routes(self, source, alias):
        table = self.tables[source.table]
        a, b, both = table.ends
        start, end = (quoted(n) for n in (a, b))
        cost = "0"
        if source.kind == "cheapest":
            if self.lite and self.big_costs:
                raise Skip("SQLite can't add up costs this big")
            cost = quoted(source.extra.name)
        cost = self.pick(cost, f"{cost}::numeric")
        links = f'select "id" as id, {start} as a, {end} as b, {cost} as cost from {quoted(table.name)}'
        if both:
            links += f' union all select "id", {end}, {start}, {cost} from {quoted(table.name)} where {start} <> {end}'
        steps = self.count_of(source.extra) if source.kind == "paths" else None
        used = self.pick("instr(w.edges, l.id)", "strpos(w.edges, l.id)")
        text = self.pick("", "::text")
        walk = (f"select a as s, b as e, 1 as hops, ('\"' || a || '\",\"' || b || '\"'){text} as nodes, "
                f"('\"' || id || '\"'){text} as edges, id as first, id as last, cost as total from links "
                f"union all select w.s, l.b, w.hops + 1, (w.nodes || ',\"' || l.b || '\"'){text}, "
                f"(w.edges || ',\"' || l.id || '\"'){text}, w.first, l.id, w.total + l.cost "
                f"from walk w join links l on l.a = w.e where {used} = 0"
                + (f" and w.hops < {steps}" if steps else ""))
        if source.kind == "reachable":
            rows = "select s, e, min(hops) as hops from walk group by s, e"
        elif steps:
            rows = f"select * from walk where hops = {steps}"
        else:
            measure = "total" if source.kind == "cheapest" else "hops"
            rows = f"select * from (select walk.*, rank() over (partition by s, e order by {measure}) as place from walk) y where place = 1"
        ends = table.fields[a][1], table.fields[b][1]
        fields = {"start": ends[0], "end": ends[1], "hops": None}
        if source.kind != "reachable":
            fields |= {"edges": (table.name,), "first": (table.name,), "last": (table.name,)}
            if ends[0] == ends[1]:
                fields["nodes"] = ends[0]
        self.route_tables = fields
        return f"(with recursive links as ({links}), walk as ({walk}) {rows}) {alias}", fields

    def route_field(self, base, name):
        tables = self.route_tables[name]
        if name == "hops":
            return Sql(f"{base.alias}.hops", "int")
        if name not in ("nodes", "edges"):
            return Sql(f"{base.alias}.{ {'start': 's', 'end': 'e'}.get(name, name)}", "row", tables=tables)
        alias, item = self.fresh("r"), self.fresh("j")
        array = f"'[' || {base.alias}.{name} || ']'"
        each = self.pick(f"json_each({array}) {item}",
                         f"json_array_elements_text(({array})::json) with ordinality {item}(value, key)")
        return Rows(f"{each} join {quoted(tables[0])} {alias} on {alias}.\"id\" = {item}.value", "", tables[0], alias,
                    f"{item}.key")

    # Reads

    def select(self, s):
        alias, route = "r0", None
        if s.source.kind == "table":
            source = f"{quoted(s.source.table)} {alias}"
            row = Sql(f'{alias}."id"', "row", tables=(s.source.table,), alias=alias)
        else:
            source, route = self.routes(s.source, alias)
            row = Sql("", "route", alias=alias)
        scope = Scope(row, s.alias, None, route)
        where = f" where {self.condition(s.where, scope)}" if s.where else ""
        if s.group or self.has_total(s, scope):
            source, scope = self.grouped(s, scope, source, where)
            columns, order, having = self.outputs(s, scope)
            inside = ", ".join([*scope.key_columns, *scope.totals]) or "1 as one"
            body = f"from (select {inside} {source}) g" + scope.group_by + (f" having {having}" if having else "")
        else:
            columns, order, _ = self.outputs(s, scope)
            body = f"from {source}{where}"
        for c in columns:
            self.exact_only(c)
        names = [f"c{i}" for i in range(1, len(columns) + 1)]
        made = [f"{c.code} as {n}" for c, n in zip(columns, names)]
        ordering = []
        for i, (found, at, down) in enumerate(order, 1):
            if at is not None:
                ordering.append(self.ordering(replace(columns[at], code=f"q.c{at + 1}"), down))
            else:
                self.exact_only(found)
                made.append(f"{self.sorting(found)} as o{i}")
                ordering.append(self.ordering(Sql(f"q.o{i}", "text"), down))
        rows = f"from (select {'distinct ' if s.distinct else ''}{', '.join(made)} {body}) q"
        ordered = f"order by {', '.join(ordering)}" if ordering else ""
        sql = f"select {', '.join(f'q.{n}' for n in names)} {rows} {ordered}{self.page(s)}"
        ties = f"select count(*) from (select rank() over ({ordered}) as place {rows}) z group by place order by place"
        return Query(sql, tuple(c.type for c in columns), ties, tuple(self.ones), self.late)

    def outputs(self, s, scope):
        columns = [self.value(c.value, scope) for c in s.columns]
        for c in columns:
            if isinstance(c, Rows) or c.kind in ("row", "route"):
                raise Disagree("The reference let a row be a column.")
        having = self.condition(s.having, scope) if s.having else None
        # A column has its type by now, so what it's compared with can't change it.
        headings = {c.heading: replace(sql, raw=None, soft="") for c, sql in zip(s.columns, columns)}
        names, shapes = [c.heading for c in s.columns], [shape(c.value) for c in s.columns]
        order = []
        for tree, down in s.order:
            at = names.index(tree.name) if isinstance(tree, t.Name) and tree.name in names else None
            # `cost + 1` isn't the column with the same text if `cost` is a heading here.
            if at is None and shape(tree) in shapes and not self.bare_names(tree) & headings.keys():
                at = shapes.index(shape(tree))
            sorting = replace(scope, headings=headings)
            order.append((None if at is not None else self.value(tree, sorting), at, down))
        return columns, order, having

    def has_total(self, s, scope):
        trees = [c.value for c in s.columns] + [n for n, _ in s.order] + ([s.having] if s.having else [])
        return any(self.total_in(tree, scope) for tree in trees)

    def total_in(self, tree, scope):
        """Whether a total over the statement's own rows is anywhere in an expression."""
        if isinstance(tree, t.Call):
            if tree.name in t.TOTALS and tree.small is None:
                arg = tree.args[0]
                return not (tree.name == "count" and isinstance(arg, (t.Name, t.Dot)) and self.rows(arg, scope, quiet=True))
            return False
        if dataclasses.is_dataclass(tree):
            return any(self.total_in(getattr(tree, f.name), scope) for f in dataclasses.fields(tree))
        return isinstance(tree, tuple) and any(self.total_in(x, scope) for x in tree)

    def grouped(self, s, scope, source, where):
        """Works out the keys and what's added in an inner query, so the outer one only sees whole groups."""
        found = [self.value(g, scope) for g in s.group]
        for key in found:
            self.exact_only(key)
        keys = [(self.meaning(g, scope), replace(k, code=f"g.k{i}", alias="", raw=None, soft=""))
                for i, (g, k) in enumerate(zip(s.group, found), 1)]
        group_by = f" group by {', '.join(f'g.k{i}' for i in range(1, len(found) + 1))}" if found else ""
        return f"from {source}{where}", replace(scope, keys=keys, totals=[], group_by=group_by, key_columns=tuple(
            f"{k.code} as k{i}" for i, k in enumerate(found, 1)))


def translate(text, params, tables, dialect, **facts):
    """Gives a Query for a request that's one select. Raises Skip if SQL can't answer it the same way."""
    statements = t.parse(text)
    if len(statements) != 1 or not isinstance(statements[0], t.Select):
        raise Skip("it isn't a single read")
    return Translator(tables, params, dialect, **facts).select(statements[0])
