"""Works out what every name means and what type everything has, before any row is read.

It turns the parse tree into a tree of the nodes below. Each one knows its type. Two nodes are
equal when they mean the same thing, however they were written, which is how `group by` and
`select distinct` recognise a repeated expression.
"""
from dataclasses import dataclass, field, replace
from difflib import get_close_matches
from fractions import Fraction

from . import search
from . import text as t
from .errors import Refused
from .schema import NOW, Declarer
from .values import (ANY_DECIMAL, BOOLEAN, FLOAT, ID, INT, MOST_DIGITS, MOST_PLACES, NULL, SIMPLE, SORTABLE, TEXT,
                     Ref, Type, Unkept, check_json, check_text, decimal, fits_decimal, read_decimal, read_int, read_number,
                     read_text_as, read_vector, shorten, to_float)


MOST_LISTS = 32     # how many lists can be inside each other


def lists_deep(type):
    return 1 + max(map(lists_deep, type.items), default=0) if type.name == "list" else 0


# What a request means

@dataclass(frozen=True)
class Node:
    type: Type = field(compare=False)
    at: int = field(compare=False)
    said: str = field(compare=False, repr=False)      # the words in the request, for messages


@dataclass(frozen=True)
class Value(Node):
    """A literal or a parameter. `soft` says it can still take the type of what it meets."""
    kind: str
    value: object
    soft: str = field(default="", compare=False)      # quoted, param, number or named
    param: str = ""     # the parameter's name. Two that hold the same value now aren't the same expression.


@dataclass(frozen=True)
class Row(Node):
    """The current row at one level. The statement's own row is level 0, and a small table inside it is level 1."""
    level: int


@dataclass(frozen=True)
class Get(Node):
    """One field of one row."""
    base: Node
    name: str


@dataclass(frozen=True)
class Back(Node):
    """The small table of rows that point back at `base`."""
    base: Node
    name: str
    table: str
    field: str | None


@dataclass(frozen=True)
class All(Node):
    """Every row of a table."""
    table: str


@dataclass(frozen=True)
class Sum(Node):
    first: Node
    rest: tuple         # (sign, node, type so far)


@dataclass(frozen=True)
class Minus(Node):
    value: Node


@dataclass(frozen=True)
class Same(Node):
    """A comparison."""
    sign: str
    left: Node
    right: Node


@dataclass(frozen=True)
class Missing(Node):
    value: Node
    wanted: bool


@dataclass(frozen=True)
class Opposite(Node):
    value: Node


@dataclass(frozen=True)
class Both(Node):
    """`and` or `or` over two or more conditions."""
    word: str
    parts: tuple


@dataclass(frozen=True)
class Turn(Node):
    """A value turned into a type it fits, such as a number saved in a decimal field."""
    value: Node


@dataclass(frozen=True)
class Search(Node):
    """matches, matches_all, score or distance. `wanted` is the words as they were written, or a vector."""
    function: str
    field: Node
    wanted: Value


@dataclass(frozen=True)
class Local(Node):
    """A function over a small table."""
    function: str
    how: str
    args: tuple
    source: Node
    level: int
    where: Node | None
    order: tuple
    limit: int | None
    offset: int


@dataclass(frozen=True)
class Total(Node):
    """A total over the statement's rows, or over one group of them. No argument means count(*)."""
    function: str
    how: str
    arg: Node | None


@dataclass(frozen=True)
class Heading(Node):
    """A column of the answer, used in order by."""
    index: int


# What a statement does

@dataclass(frozen=True)
class Routes:
    kind: str
    table: str
    steps: int | None
    cost: str | None
    at: int


@dataclass(frozen=True)
class Read:
    source: object      # All or Routes
    where: Node | None
    total: bool         # whether rows are gathered into groups
    group: tuple
    having: Node | None
    headings: tuple
    columns: tuple
    distinct: bool
    order: tuple        # (node, whether it's desc)
    oldest: bool        # whether rows that tie come back oldest first
    limit: int | None
    offset: int


@dataclass(frozen=True)
class Change:
    action: str
    table: str
    one: bool
    sets: tuple         # (field, node)
    where: Node | None
    at: int


@dataclass(frozen=True)
class Make:
    table: str


def parts(node):
    """The nodes directly inside one."""
    match node:
        case Get() | Back():
            return (node.base,)
        case Search():
            return (node.field,)
        case Sum():
            return (node.first, *(n for _, n, _ in node.rest))
        case Minus() | Missing() | Opposite() | Turn():
            return (node.value,)
        case Same():
            return (node.left, node.right)
        case Both():
            return node.parts
        case Total():
            return (node.arg,) if node.arg else ()
        case Local():
            return (node.source, *((node.where,) if node.where else ()), *node.args, *(n for n, _ in node.order))
    return ()


def everything(node):
    yield node
    for part in parts(node):
        yield from everything(part)


def ranks(node, columns):
    """Whether a sort key uses a score or a distance, perhaps through a heading."""
    return any(isinstance(n, Search) and n.function in ("score", "distance")
               or isinstance(n, Heading) and ranks(columns[n.index], ()) for n in everything(node))


def outer_levels(node):
    """The rows a node reads that aren't its own. A `one` with none can be looked up once."""
    return {n.level for n in everything(node) if isinstance(n, Row) and n.level < node.level}


@dataclass
class Scope:
    """Where a name is being read. `outer` is the row around a small table."""
    level: int
    row: Type | None                # None inside an insert, which has no row
    fields: dict                    # name to type, for a route
    alias: str | None = None
    outer: "Scope | None" = None
    headings: tuple | None = None   # (names, columns) in order by
    totals: str = ""                # why a total can't stand here, or nothing if it can
    rule: bool = False              # inside a table's check


NO_TOTAL_HERE = "A total can't stand inside a small table's function. Use sum(field from rows) for the inner one."


class Checker:
    def __init__(self, schema, params, text=""):
        self.schema, self.params, self.text = schema, params, text
        self.declarer = Declarer(schema, self)
        from .structure import Changer      # It uses the nodes above, so it can't be read any sooner.
        self.changer = Changer(self)

    def request(self, statements):
        plans = [self.statement(s) for s in statements]
        self.changer.end_list()
        self.declarer.finish()
        return plans

    def statement(self, s):
        own = self.changer.statement(s)
        if own:
            return own
        if isinstance(s, t.Select):
            return self.select(s)
        if isinstance(s, t.Create):
            return Make(self.declarer.declare(s).name)
        if isinstance(s, t.CreateIndex):
            return Make(self.declarer.index(s).name)
        return self.change(s)

    # Errors that suggest a fix

    def suggest(self, name, choices):
        close = get_close_matches(name, choices, 1)
        if close:
            return f"Did you mean {close[0]!r}?"
        return f"Choose from {', '.join(sorted(choices))}." if choices else "There aren't any yet."

    def no_table(self, name, at):
        return Refused("unknown_table", f"There's no table called {name!r}. "
                       + self.suggest(name, self.schema.tables), at)

    def no_field(self, owner, name, choices, at):
        return Refused("unknown_field", f"{owner} has no {name!r}. {self.suggest(name, choices)}", at)

    def table(self, name, at):
        if name not in self.schema.tables:
            raise self.no_table(name, at)
        return self.schema.tables[name]

    def said(self, tree):
        return self.text[tree.at:tree.end]

    # Names

    def name(self, tree, scope, headings=False):
        if headings and scope.headings and tree.name in scope.headings[0]:
            index = scope.headings[0].index(tree.name)
            return Heading(scope.headings[1][index].type, tree.at, self.said(tree), index)
        found = self.find(tree, scope)
        if found is not None:
            return found
        raise self.lost(tree, scope)

    def find(self, tree, scope):
        """A name is one of this row's own fields first, then the name given to a row around it."""
        if scope.row and tree.name in self.names(scope.row, scope.fields, tree.at):
            return self.member(Row(scope.row, tree.at, self.said(tree), scope.level), tree.name, tree, scope)
        around = scope
        while around:
            if around.alias == tree.name:
                return Row(around.row, tree.at, self.said(tree), around.level)
            around = around.outer
        return None

    def lost(self, tree, scope):
        around, tip = scope.outer, ""
        while around and not tip:
            if around.row and tree.name in self.names(around.row, around.fields, tree.at):
                tip = f" {self.owner(around)} does. Name that row with as, then say which one you mean."
            around = around.outer
        if scope.row is None:
            tip = tip or " An insert has no row to read from yet. Text goes in single quotes."
            return Refused("unknown_field", f"There's no field called {tree.name!r} here.{tip}", tree.at)
        if tip:
            return Refused("unknown_field", f"{self.owner(scope)} has no {tree.name!r}.{tip}", tree.at)
        return self.no_field(self.owner(scope), tree.name, self.names(scope.row, scope.fields, tree.at), tree.at)

    def owner(self, scope):
        return "A route" if scope.row.name == "route" else scope.row.tables[0]

    def names(self, row, fields, at):
        if row.name == "route":
            return fields
        table = self.table(row.tables[0], at)
        return ["id", *table.fields, *table.ways]

    def member(self, base, name, tree, scope):
        """What follows a dot, or a bare field name with the current row as `base`."""
        type, said = base.type, self.said(tree)
        if type.name == "rows":
            raise Refused("many_rows", f"{base.said!r} can be many rows, so it has no single {name!r}. "
                          f"Try list({name} from {base.said}) or exists({base.said} where {name} = …).", tree.at)
        if type.name == "route":
            fields = self.route_fields[base.level]
            if name not in fields:
                raise self.no_field("A route", name, fields, tree.at)
            return Get(fields[name], tree.at, said, base, name)
        if type.name != "row":
            raise Refused("unknown_field", f"{base.said!r} is {self.a(type)}, so it has no {name!r}.", tree.at)
        if len(type.tables) > 1:
            if name == "id":
                for table in type.tables:
                    self.table(table, tree.at)
                return Get(Type("table_and_id", tables=type.tables), tree.at, said, base, name)
            raise Refused("unsupported", f"{base.said!r} can be a row of {' or '.join(type.tables)}, so a dot can't "
                          f"say which fields it means yet. Only {base.said}.id works.", tree.at)
        table = self.table(type.tables[0], tree.at)
        if name == "id":
            return Get(Type("id", tables=(table.name,)), tree.at, said, base, name)
        if name in table.fields:
            ends = table.ends
            if ends and ends.both_ways and name in (ends.a, ends.b) and not scope.rule:
                raise Refused("unsupported", f"{table.name} goes both ways, so reading {name!r} would miss the links "
                              f"saved the other way round. Use paths({table.name}, 1).", tree.at)
            return Get(table.fields[name].type, tree.at, said, base, name)
        if name in table.ways:
            way = table.ways[name]
            if way.field:
                return Back(Type("rows", tables=(way.table,)), tree.at, said, base, name, way.table, way.field)
            link = self.schema.tables[way.table]
            return Back(replace(link.fields[link.ends.a].type, name="rows"), tree.at, said, base, name, way.table, None)
        raise self.no_field(table.name, name, self.names(type, None, tree.at), tree.at)

    def a(self, type):
        word = str(type)
        return ("an " if word[0] in "aeiou" else "a ") + word

    # Expressions

    def one_value(self, node):
        """Refuses a small table where a single value or row is needed."""
        if node.type.name == "rows":
            raise Refused("many_rows", f"{node.said!r} can be many rows. Use count, exists, sum or list to say what "
                          "you want from them.", node.at)
        return node

    def plain(self, node, doing):
        """Refuses anything but a simple value."""
        self.one_value(node)
        if node.type.name in ("row", "route"):
            tip = "" if isinstance(node, Value) else f" Pick a field, such as {node.said}.{self.example(node.type)}."
            raise Refused("whole_row", f"{node.said!r} is a whole row, and {doing} needs one value.{tip}", node.at)
        return node

    def example(self, type):
        if type.name == "route":
            return "hops"
        table = self.schema.tables.get(type.tables[0]) if len(type.tables) == 1 else None
        plain = [f.name for f in table.fields.values() if f.type.name in SORTABLE] if table else []
        return plain[0] if plain else "id"

    def different(self, node, doing):
        """For what only has to tell values apart. An ID with its table can do that, though nothing puts it in order."""
        return self.plain(node, doing) if node.type.name == "table_and_id" else self.sortable(node, doing)

    def sortable(self, node, doing):
        self.plain(node, doing)
        if node.type.name == "table_and_id":
            raise Refused("type_mismatch", f"{node.said!r} can be the ID of a row in several tables, and nothing says "
                          f"which table comes first, so {doing} can't use it.", node.at)
        if node.type.name not in SORTABLE | {"null"}:
            raise Refused("type_mismatch", f"{node.said!r} is {self.a(node.type)}, and {doing} can't use one.", node.at)
        return node

    def condition(self, tree, scope):
        node = self.one_value(self.expression(tree, scope))
        if node.type.name == "row":
            raise Refused("whole_row", f"{node.said!r} is a whole row, not true or false. Compare it with something.",
                          node.at)
        if isinstance(node, Value) and node.type == NULL and not node.soft:
            raise Refused("type_mismatch", "null is neither true nor false. To test for a missing value, say is null.",
                          node.at)
        if node.type.name not in ("boolean", "null"):
            raise Refused("type_mismatch", f"{node.said!r} is {self.a(node.type)}, not true or false. Compare it with "
                          "something.", node.at)
        return node

    def expression(self, tree, scope):
        at, said = tree.at, self.said(tree)
        match tree:
            case t.Literal():
                return self.literal(tree)
            case t.Param():
                if scope.rule:
                    raise Refused("bad_rule", f"A check is saved with the table, so it can't use {said}.", at)
                return self.param(tree)
            case t.Name():
                return self.name(tree, scope, headings=True)
            case t.Dot():
                return self.member(self.base(tree.base, scope), tree.name, tree, scope)
            case t.Negative():
                value = self.number(self.expression(tree.value, scope), "-")
                return Minus(value.type, at, said, value)
            case t.Arithmetic():
                return self.arithmetic(tree, scope)
            case t.Not():
                return Opposite(BOOLEAN, at, said, self.condition(tree.value, scope))
            case t.Logic():
                return Both(BOOLEAN, at, said, tree.word, tuple(self.condition(p, scope) for p in tree.parts))
            case t.IsNull():
                value = self.one_value(self.expression(tree.value, scope))
                if value.type.name in ("list", "route"):
                    raise Refused("type_mismatch", f"{value.said!r} is never missing, so there's nothing to test.",
                                  value.at)
                return Missing(BOOLEAN, at, said, value, tree.wanted)
            case t.Compare():
                return self.compare(tree, scope)
            case t.Call():
                return self.call(tree, scope)
        raise AssertionError(tree)

    def base(self, tree, scope):
        """What stands before a dot. A heading is never a row, so it doesn't count here."""
        return self.name(tree, scope) if isinstance(tree, t.Name) else self.expression(tree, scope)

    def literal(self, tree):
        said = self.said(tree)
        if tree.kind == "null":
            return Value(NULL, tree.at, said, "null", None)
        if tree.kind == "boolean":
            return Value(BOOLEAN, tree.at, said, "boolean", tree.value)
        if tree.kind == "text":
            return Value(TEXT, tree.at, said, "text", tree.value, "quoted")
        if tree.kind == "uuid":     # The ID of a row in any table, until it meets one.
            return Value(ID, tree.at, said, "id", read_text_as(tree.value, ID, tree.at), "uuid")
        if tree.kind in t.TYPED:
            return Value(SIMPLE[tree.kind], tree.at, said, tree.kind, read_text_as(tree.value, SIMPLE[tree.kind], tree.at))
        found = read_number(tree.value)
        if found is None and "e" in tree.value.lower():
            raise Refused("bad_value", f"{shorten(said)} is too big or too close to zero for a float to hold.", tree.at)
        if found is None:
            raise Refused("bad_value", f"{shorten(said)} can't be kept exactly. A decimal has up to {MOST_DIGITS} digits, "
                          f"and up to {MOST_PLACES} of them after the point.", tree.at)
        return Value(found[0], tree.at, said, found[0].name, found[1], "number")

    def param(self, tree):
        return replace(self.param_value(tree), param=tree.name)

    def param_value(self, tree):
        if tree.name not in self.params:
            raise Refused("unknown_param", f"There's no value for ${tree.name}. "
                          + self.suggest(tree.name, self.params), tree.at)
        value, at, said = self.params[tree.name], tree.at, self.said(tree)
        if value is None:
            return Value(NULL, at, said, "null", None, "param")
        if isinstance(value, bool):
            return Value(BOOLEAN, at, said, "boolean", value, "param")
        if isinstance(value, str):
            return Value(TEXT, at, said, "text", check_text(value, at), "param")
        if isinstance(value, float):
            return Value(FLOAT, at, said, "float", value + 0.0, "number")
        if isinstance(value, Unkept):
            raise Refused("bad_value", f"The value of ${tree.name} {value.why}.", at)
        if isinstance(value, int):
            return Value(INT, at, said, "int", value, "number")
        return self.reference(tree) if self.names_a_row(tree) else self.json_param(tree)

    def json_param(self, tree):
        return Value(Type("json"), tree.at, self.said(tree), "json", check_json(self.params[tree.name], tree.at), "param", tree.name)

    def names_a_row(self, tree):
        """Whether this is a parameter such as {"table": "Post", "id": "…"}. An object with anything else in it is JSON."""
        said = isinstance(tree, t.Param) and self.params.get(tree.name)
        return isinstance(said, dict) and set(said) == {"table", "id"} and all(isinstance(v, str) for v in said.values())

    def reference(self, tree):
        """A parameter that says which row it means, and in which table."""
        said, at = self.params[tree.name], tree.at
        table = self.table(said["table"], at).name
        return Value(Type("table_and_id", tables=(table,)), at, self.said(tree), "table_and_id",
                     Ref(table, read_text_as(said["id"], ID, at)), "named")

    def new_value(self, tree, wanted, scope):
        """What a field is set to. In a JSON field, an object that could name a row is only JSON."""
        return self.json_param(tree) if wanted.name == "json" and self.names_a_row(tree) else self.expression(tree, scope)

    def meet(self, node, other):
        """Lets a quoted literal, a parameter or a number literal take the type of what it meets."""
        if not isinstance(node, Value) and not self.only_numbers(node):
            return node
        soft, kind = getattr(node, "soft", "number"), other.type.name
        if soft == "uuid" and kind in ("id", "row") and len(other.type.tables) == 1:
            return self.meet(replace(node, type=TEXT, soft="quoted"), other)
        if soft == "named" and kind == "row":
            return replace(node, type=replace(node.type, name="row"), kind="row")
        if node.type == TEXT:
            if kind in ("date", "time", "timestamp", "enum", "bytes", "id") or kind == "row" and len(other.type.tables) == 1:
                return replace(node, type=other.type, kind=str(other.type), soft="",
                               value=read_text_as(node.value, other.type, node.at))
            if soft == "param" and kind in ("int", "decimal"):
                return self.number_from_text(node, kind)
        if kind == "float" and node.type.name in ("int", "decimal") and soft == "number":
            return Turn(FLOAT, node.at, node.said, node)
        return node

    def only_numbers(self, node):
        """Whether an expression is made of nothing but number literals and parameters."""
        return isinstance(node, (Value, Sum, Minus)) and all(
            isinstance(n, (Sum, Minus)) or isinstance(n, Value) and n.soft == "number" for n in everything(node))

    def number_from_text(self, node, meets=None):
        """Exact numbers travel as text, so a text parameter can be one."""
        whole = read_int(node.value)
        if whole is not None:
            return replace(node, type=INT, kind="int", value=whole, soft="")
        found = read_decimal(node.value)
        if found is None or found[1] == 0 and "." not in node.value and meets != "decimal":
            raise Refused("bad_value", f"{node.said} is {shorten(node.value)}, which isn't a number that fits here.",
                          node.at)
        return replace(node, type=decimal(found[1]), kind="decimal", value=found[0], soft="")

    def number(self, node, doing):
        self.plain(node, doing)
        if isinstance(node, Value) and node.type == TEXT and node.soft == "param":
            node = self.number_from_text(node)
        if node.type.name not in ("int", "decimal", "float", "null"):
            raise Refused("type_mismatch", f"{node.said!r} is {self.a(node.type)}, and {doing} needs a number.", node.at)
        return node

    def arithmetic(self, tree, scope):
        nodes = [self.plain(self.expression(tree.first, scope), "a sum")]
        nodes += [self.plain(self.expression(n, scope), "a sum") for _, n in tree.rest]
        # A float anywhere makes the number literals around it floats.
        if any(n.type == FLOAT for n in nodes):
            nodes = [self.meet(n, Value(FLOAT, 0, "", "float", None)) for n in nodes]
        else:
            nodes = [self.number_from_text(n, "decimal" if any(m.type.name == "decimal" for m in nodes) else None)
                     if isinstance(n, Value) and n.type == TEXT and n.soft == "param" else n for n in nodes]
        signs = [sign for sign, _ in tree.rest]
        for node, sign in zip(nodes, [signs[0], *signs]):
            if isinstance(node, Value) and node.type == TEXT and node.soft == "param":     # Only beside a float.
                raise Refused("type_mismatch", f"{node.said} is text, and {sign!r} here works with floats. Send a JSON "
                              "number, such as 1.5, with no quotes around it.", node.at)
            self.number(node, f"{sign!r}")
        so_far, rest = nodes[0].type, []
        for sign, node in zip(signs, nodes[1:]):
            so_far = self.sum_type(sign, so_far, node.type, node.at)
            rest.append((sign, node, so_far))
        return Sum(so_far, tree.at, self.said(tree), nodes[0], tuple(rest))

    def sum_type(self, sign, a, b, at):
        if FLOAT in (a, b):
            if {a, b} <= {FLOAT, NULL}:
                return FLOAT
            raise Refused("type_mismatch", f"{sign!r} can't mix a float with an exact {a if b == FLOAT else b}.", at)
        if a == b == NULL:
            return NULL
        if sign == "/":
            return ANY_DECIMAL
        if NULL in (a, b):
            return a if b == NULL else b
        if a == b == INT:
            return INT
        if None in (p := [0 if x == INT else x.places for x in (a, b)]):
            return ANY_DECIMAL
        places = sum(p) if sign == "*" else max(p)
        if places > MOST_PLACES:
            raise Refused("number_overflow", f"Multiplying {a} by {b} needs {places} decimal places, and the most is "
                          f"{MOST_PLACES}.", at)
        return decimal(places)

    def compare(self, tree, scope):
        left = self.one_value(self.expression(tree.left, scope))
        right = self.one_value(self.expression(tree.right, scope))
        for side in (tree.left, tree.right):
            if isinstance(side, t.Literal) and side.kind == "null":
                other = self.said(tree.right if side is tree.left else tree.left)
                fix = f"Say {other} {'is not null' if tree.sign == '!=' else 'is null'}."
                raise Refused("use_is_null", f"Nothing is ever equal to null, or more or less than it. {fix}", side.at)
        if isinstance(left, (Get, Row)) and left == right:
            raise Refused("same_both_sides", f"Both sides are the same {left.said!r}. To mean a row further out, name "
                          "it with as and say which one.", tree.at)
        left, right = self.meet(left, right), self.meet(right, left)
        for node in (left, right):
            if node.type.name in ("list", "json", "route", "vector"):
                raise Refused("type_mismatch", f"{node.said!r} is {self.a(node.type)}, which can't be compared.", node.at)
        if not self.comparable(left.type, right.type) or all(getattr(n, "soft", "") == "named" for n in (left, right)):
            raise Refused("type_mismatch", f"Can't compare {left.said!r}, which is {self.a(left.type)}, with "
                          f"{right.said!r}, which is {self.a(right.type)}.", tree.at)
        if tree.sign not in ("=", "!="):
            self.sortable(left, f"{tree.sign!r}")
            self.sortable(right, f"{tree.sign!r}")
        # An ID from one table meets one that says its table, so it has to say its own.
        left, right = (Turn(b.type, a.at, a.said, a) if a.type.name == "id" and b.type.name == "table_and_id" else a
                       for a, b in ((left, right), (right, left)))
        return Same(BOOLEAN, tree.at, self.said(tree), tree.sign, left, right)

    def comparable(self, a, b):
        if NULL in (a, b) or a.name in ("int", "decimal") and b.name in ("int", "decimal"):
            return True
        if a.name != b.name and {a.name, b.name} != {"id", "table_and_id"}:
            return False
        if a.name in ("row", "id", "table_and_id"):
            return bool(set(a.tables) & set(b.tables)) or a == b == ID
        return a.name != "enum" or a.choices == b.choices

    # Functions

    def call(self, tree, scope):
        if scope.rule:
            raise Refused("bad_rule", f"A check reads its own row and nothing else, so it can't use {tree.name}(…).",
                          tree.at)
        if tree.name == "now":
            raise Refused("unsupported", "now() only works as a starting value for a timestamp. Pass the time as a "
                          "parameter.", tree.at)
        if tree.name in t.ROUTES:
            raise Refused("unsupported", f"{tree.name}(…) only works straight after from.", tree.at)
        if tree.name in t.SEARCH:
            return self.search(tree, scope)
        if tree.name not in t.SMALL:
            raise Refused("unknown_function", f"There's no function called {tree.name!r}. "
                          + self.suggest(tree.name, (*t.SMALL, *t.SEARCH)), tree.at)
        if tree.how == "distinct" and tree.name in ("sum", "avg"):
            raise Refused("distinct_total", f"{tree.name}(distinct …) would drop equal amounts from different rows. "
                          "Start from the rows you want to add.", tree.at)
        if tree.how and (tree.how, tree.name) not in {("distinct", "count"), ("distinct", "list"), ("all", "sum"),
                                                      ("all", "avg")}:
            raise Refused("unsupported", f"{tree.name} doesn't take {tree.how}.", tree.at)
        if tree.small:
            return self.local(tree, scope, self.source(tree.small.source, scope))
        arg = tree.args[0]
        if tree.name == "count" and isinstance(arg, (t.Name, t.Dot, t.Call)):
            rows = self.rows(arg, scope)
            if rows:
                small = t.Small(arg.at, arg.end, arg)
                return self.local(replace(tree, args=(t.Star(arg.at, arg.at),), small=small), scope, rows)
        if scope.totals:
            raise Refused("misplaced_total", f"{self.said(tree)!r} has no rows to add up here. {scope.totals}", tree.at)
        inner = replace(scope, headings=None, totals="A total can't go inside another one. "
                        "Use sum(field from rows) for the inner one.")
        if isinstance(arg, t.Star):
            return Total(INT, tree.at, self.said(tree), "count", tree.how, None)
        node = self.expression(arg, inner)
        type = self.total_type(tree, node, scope.level)
        if tree.name in ("sum", "avg"):
            node = self.number(node, tree.name)
        return Total(type, tree.at, self.said(tree), tree.name, tree.how, node)

    def search(self, tree, scope):
        """What to look for is settled here, before any row is read. A name in the brackets is never a heading."""
        first, second = tree.args
        kind = "vector" if tree.name == "distance" else "text"
        wrong = Refused("type_mismatch", f"{tree.name} needs a {kind} field first, and {self.said(first)!r} isn't one.", first.at)
        if not isinstance(first, (t.Name, t.Dot)):
            raise wrong
        field = self.expression(first, replace(scope, headings=None))
        if not isinstance(field, Get) or field.type.name != kind:
            raise wrong
        if kind == "vector":
            wanted = self.vector(second, field.type)
            if wanted is None or wanted.value is None:
                raise self.not_fixed(tree, second) if wanted is None else Refused(
                    "bad_value", f"{wanted.said} is missing, so there's nothing to measure from.", wanted.at)
            return Search(FLOAT, tree.at, self.said(tree), tree.name, field, wanted)
        table = self.schema.tables[field.base.type.tables[0]]
        if all(name != field.name for _, name in table.searched):
            raise Refused("no_text_index", f"{table.name}.{field.name} has no text index, so it can't be searched. Make one "
                          f"with create text index on {table.name} ({field.name}).", field.at)
        wanted = self.words(tree, second)
        return Search(FLOAT if tree.name == "score" else BOOLEAN, tree.at, self.said(tree), tree.name, field, wanted)

    def not_fixed(self, tree, second):
        return Refused("type_mismatch", f"What {tree.name} looks for is quoted text or a parameter, and "
                       f"{self.said(second)!r} is neither.", second.at)

    def words(self, tree, second):
        node = self.param(second) if isinstance(second, t.Param) else self.literal(second) if isinstance(second, t.Literal) else None
        if node is None or node.type not in (TEXT, NULL):
            raise self.not_fixed(tree, second)
        size = len((node.value or "").encode())
        if size > search.MOST_TEXT:
            raise Refused("too_many_words", f"A search can have {search.MOST_TEXT:,} bytes of text, and this one has {size:,}.", node.at)
        words = search.count_words(node.value or "")
        if not words:
            raise Refused("no_words", f"{node.said} has no words in it, so there's nothing to look for.", node.at)
        if len(words) > search.MOST_WORDS:
            raise Refused("too_many_words", f"A search can have {search.MOST_WORDS:,} different words, and this one has "
                          f"{len(words):,}.", node.at)
        return node

    def vector(self, tree, type):
        """A list in a parameter or in text, read as the vector it meets. Gives None for anything else that's written.
        A parameter is looked at as it was sent, because a vector can take numbers that JSON can't keep."""
        at, said = tree.at, self.said(tree)
        if isinstance(tree, t.Param) and isinstance(found := self.params.get(tree.name), list):
            return Value(type, at, said, "vector", read_vector(found, type, at))
        node = self.param(tree) if isinstance(tree, t.Param) else self.literal(tree) if isinstance(tree, t.Literal) else None
        if node is None or node.type not in (TEXT, NULL):
            return None
        return node if node.type == NULL else replace(node, type=type, kind="vector", soft="",
                                                      value=read_text_as(node.value, type, at))

    def rows(self, tree, scope):
        """The small table a tree names, or None if it's something else."""
        if isinstance(tree, t.Name):
            found = self.find(tree, scope)
            if found is None and tree.name in self.schema.tables:
                return All(Type("rows", tables=(tree.name,)), tree.at, self.said(tree), tree.name)
        elif isinstance(tree, t.Dot):
            found = self.member(self.base(tree.base, scope), tree.name, tree, scope)
        else:
            return None
        return found if found and found.type.name == "rows" else None

    def source(self, tree, scope):
        rows = self.rows(tree, scope)
        if rows:
            return rows
        if isinstance(tree, t.Name) and self.find(tree, scope) is None:
            owner = self.names(scope.row, scope.fields, tree.at) if scope.row else []
            raise Refused("unknown_table", f"There's no table or way back called {tree.name!r}. "
                          + self.suggest(tree.name, [*owner, *self.schema.tables]), tree.at)
        found = self.expression(tree, replace(scope, headings=None))
        raise Refused("type_mismatch", f"{self.said(tree)!r} is {self.a(found.type)}, not a small table. "
                      + (f"Test it with {self.said(tree)} is not null." if found.type.name == "row" else ""), tree.at)

    def local(self, tree, scope, source):
        """A function over a small table. Bare names inside belong to that table."""
        small, at, said = tree.small, tree.at, self.said(tree)
        row = replace(source.type, name="row")
        inner = Scope(scope.level + 1, row, {}, None, scope, None, NO_TOTAL_HERE)
        self.add_alias(inner, small.alias, small.at)
        where = self.condition(small.where, inner) if small.where else None
        args = () if tree.args and isinstance(tree.args[0], t.Star) else tuple(
            self.expression(a, inner) for a in tree.args)
        order = tuple((self.sort_key(n, inner), down) for n, down in small.order)
        limit, offset = self.page(small)
        if tree.name == "one":
            type = row
        elif tree.name == "exists":
            type = BOOLEAN
        elif tree.name == "list":
            for arg in args:
                self.plain(arg, "a list")
                if tree.how:
                    self.different(arg, "distinct")
            if tree.how:
                self.selected_only(order, args)
            type = Type("list", items=tuple(a.type for a in args))
            if lists_deep(type) > MOST_LISTS:
                raise Refused("too_deep", f"This puts lists more than {MOST_LISTS} deep, one inside another.", at)
        elif not args:
            type = INT
        else:
            type = self.total_type(tree, args[0], inner.level)
            if tree.name in ("sum", "avg"):
                args = (self.number(args[0], tree.name),)
        return Local(type, at, said, tree.name, tree.how, args, source, inner.level, where, order, limit, offset)

    def total_type(self, tree, arg, level):
        """Checks what a total adds up, and gives the type of the result."""
        name = tree.name
        if name == "count":
            self.one_value(arg)
            if tree.how:
                if arg.type.name in ("list", "json", "vector"):
                    raise Refused("type_mismatch", f"{arg.said!r} is {self.a(arg.type)}, and distinct can't compare "
                                  "one.", arg.at)
            elif arg.type.name == "row":
                raise Refused("count_row", f"The same row can turn up twice. Use count(distinct {arg.said}) for "
                              "different rows, or count(*) for every match.", tree.at)
            if arg.type.name == "route":
                raise Refused("whole_row", "Every route is different. Use count(*).", arg.at)
            return INT
        if name in ("min", "max"):
            self.sortable(arg, name)
            return arg.type
        arg = self.number(arg, name)
        if arg.type == NULL:
            raise Refused("type_mismatch", f"{name} needs a number, and {arg.said!r} is always missing.", arg.at)
        if not tree.how and self.dotted(arg, level):
            raise Refused("repeats", f"{arg.said!r} belongs to another row, which could be added more than once. Start "
                          f"from that row's table, or say {name}(all …) to add it every time.", tree.at)
        return arg.type if name == "sum" or arg.type == FLOAT else ANY_DECIMAL

    def dotted(self, node, level):
        """Whether a value was read through a dot, so the same row's value could turn up twice."""
        if isinstance(node, (Get, Back)):
            return not (isinstance(node.base, Row) and node.base.level == level)
        if isinstance(node, Local):
            inside = node.function in ("min", "max") and any(self.dotted(a, node.level) for a in node.args)
            return inside or self.dotted(node.source, level)
        return any(self.dotted(p, level) for p in parts(node))

    def sort_key(self, tree, scope):
        node = self.sortable(self.expression(tree, scope), "order by")
        if self.constant(node):
            raise Refused("bad_sort", f"{node.said!r} is the same for every row, so it can't sort them. Use a field "
                          "or a heading.", node.at)
        return node

    def constant(self, node):
        return all(isinstance(n, (Value, Sum, Minus, Same, Missing, Opposite, Both, Turn)) for n in everything(node))

    def selected_only(self, order, columns):
        for node, _ in order:
            if node not in columns and not isinstance(node, Heading):
                raise Refused("distinct_order", f"distinct has already dropped {node.said!r}. Sort by something that's "
                              "selected.", node.at)

    def page(self, tree):
        limit = self.whole(tree.limit, "limit", 0) if tree.limit else None
        return limit, self.whole(tree.offset, "offset", 0) if tree.offset else 0

    def whole(self, tree, what, least):
        if isinstance(tree, t.Literal):
            value = read_int(tree.value)
        else:
            node = self.json_param(tree) if self.names_a_row(tree) else self.param(tree)
            value = read_int(node.value) if node.type == TEXT else node.value if node.type == INT else None
        if value is None or value < least:
            raise Refused("bad_count", f"{what} needs a whole number, {least} or more.", tree.at)
        return value

    # Reads

    def add_alias(self, scope, alias, at):
        if not alias:
            return
        around = scope.outer
        while around:
            if around.alias == alias:
                raise Refused("duplicate_name", f"A row further out is already called {alias!r}.", at)
            around = around.outer
        if alias in self.names(scope.row, scope.fields, at):
            raise Refused("duplicate_name", f"{self.owner(scope)} already has something called {alias!r}. Pick another "
                          "name after as.", at)
        scope.alias = alias

    def select(self, s):
        source, scope = self.statement_source(s.source)
        self.route_fields = {0: scope.fields}
        self.add_alias(scope, s.alias, s.alias_at)
        rows = replace(scope, totals="Rows are chosen before they're added up. Use having to filter a total.")
        where = self.condition(s.where, rows) if s.where else None
        rows = replace(scope, totals="Groups are made before anything is added up.")
        group = tuple(self.group_key(g, rows) for g in s.group)

        columns, headings = [], []
        for c in s.columns:
            node = self.plain(self.expression(c.value, scope), "a column")
            if s.distinct:
                self.different(node, "distinct")
            if c.heading in headings:
                raise Refused("duplicate_name", f"Two columns are called {c.heading!r}. Rename one with as.", c.at)
            columns.append(node)
            headings.append(c.heading)
        having = self.condition(s.having, scope) if s.having else None
        sorting = replace(scope, headings=(headings, columns))
        order = tuple((self.sort_key(n, sorting), down) for n, down in s.order)
        limit, offset = self.page(s)

        every = [*columns, *([having] if having else []), *(n for n, _ in order)]
        total = bool(group) or any(isinstance(n, Total) for node in every for n in everything(node))
        if having and not total:
            raise Refused("having_needs_group", "having chooses between groups, and there aren't any. Use where to "
                          "choose rows.", having.at)
        if total:
            for node in every:
                self.fixed(node, group)
        if s.distinct:
            self.selected_only(order, columns)
        oldest = isinstance(source, All) and not total and not s.distinct and any(ranks(n, columns) for n, _ in order)
        return Read(source, where, total, group, having, tuple(headings), tuple(columns), s.distinct, order, oldest,
                    limit, offset)

    def group_key(self, tree, scope):
        node = self.one_value(self.expression(tree, scope))
        if node.type.name == "route":
            raise Refused("whole_row", "Every route is different, so a group would hold one. Pick a field.", node.at)
        if node.type.name != "row":
            self.different(node, "group by")
        if self.constant(node):
            raise Refused("bad_sort", f"{node.said!r} is the same for every row, so it can't make groups. Use a field.",
                          node.at)
        return node

    def fixed(self, node, group):
        """Every column of a group has to be the same for all its rows, or be a total."""
        if node in group or isinstance(node, (Total, Heading)):
            return
        if isinstance(node, Row) and node.level == 0:
            raise self.varies(node)
        if isinstance(node, Get) and isinstance(node.base, Row) and node.base.level == 0 and node.base not in group:
            raise self.varies(node)
        if isinstance(node, Back) and isinstance(node.base, Row) and node.base.level == 0 and node.base not in group:
            raise self.varies(node)
        inside = parts(node)
        if isinstance(node, Sum):
            # `a + b` can be a key and the start of `a + b + 1`.
            for n in range(len(node.rest) - 1, 0, -1):
                if replace(node, rest=node.rest[:n]) in group:
                    inside = tuple(x for _, x, _ in node.rest[n:])
                    break
        if isinstance(node, Both):      # And `a and b` of `a and b and c`.
            starts = (n for n in range(len(node.parts) - 1, 1, -1) if replace(node, parts=node.parts[:n]) in group)
            inside = node.parts[next(starts, 0):]
        for part in inside:
            self.fixed(part, group)

    def varies(self, node):
        return Refused("not_fixed", f"{node.said!r} can be different for each row that's added up. Put it in group by, "
                       "or use a total such as max.", node.at)

    def statement_source(self, s):
        table = self.table(s.table, s.table_at)
        if s.kind == "table":
            type = Type("row", tables=(table.name,))
            return All(replace(type, name="rows"), s.at, s.table, table.name), Scope(0, type, {})
        if not table.ends:
            raise Refused("bad_ends", f"{table.name} doesn't say which two fields are its ends, so there's nothing to "
                          "follow. Declare them with from a to b.", s.table_at)
        steps = self.whole(s.extra, "The number of steps", 1) if s.kind == "paths" else None
        start, end = (table.fields[n].type for n in (table.ends.a, table.ends.b))
        if start != end and steps != 1:
            raise Refused("bad_ends", f"A {table.name} goes from a {start} to a {end}, so a route can't carry on after "
                          f"one step. Use paths({table.name}, 1).", s.table_at)
        cost = self.cost_field(table, s.extra) if s.kind == "cheapest" else None
        fields = {"start": start, "end": end, "hops": INT}
        if s.kind != "reachable":
            link = Type("row", tables=(table.name,))
            fields |= {"edges": replace(link, name="rows"), "first": link, "last": link}
            if start == end:
                fields["nodes"] = replace(start, name="rows")
        return Routes(s.kind, table.name, steps, cost, s.at), Scope(0, Type("route"), fields)

    def cost_field(self, table, tree):
        if tree.name not in table.fields:
            raise self.no_field(table.name, tree.name, table.fields, tree.at)
        f = table.fields[tree.name]
        if f.type != INT or f.optional or not any(self.keeps_positive(c, f.name) for c, _ in table.checks):
            raise Refused("bad_cost", f"cheapest needs a cost that's always there and never negative. Make {f.name!r} "
                          f"a required int with check ({f.name} >= 0).", tree.at)
        return f.name

    def keeps_positive(self, rule, name):
        """Whether a check plainly says a field is zero or more, such as `cost >= 0` or `0 < cost and …`."""
        if isinstance(rule, Both) and rule.word == "and":
            return any(self.keeps_positive(p, name) for p in rule.parts)
        if not isinstance(rule, Same):
            return False
        sign, left, right = rule.sign, rule.left, rule.right
        if isinstance(left, Value):
            sign, left, right = {"<=": ">=", "<": ">"}.get(sign, "" if sign != "=" else "="), right, left
        if not (isinstance(left, Get) and isinstance(left.base, Row) and left.name == name and isinstance(right, Value)
                and right.type.name in ("int", "decimal")):
            return False
        return sign in (">=", "=") and right.value >= 0 or sign == ">" and right.value >= -1

    # Changes

    def change(self, s):
        table = self.table(s.table, s.table_at)
        action = type(s).__name__.lower()
        scope = Scope(0, None if action == "insert" else Type("row", tables=(table.name,)), {},
                      totals="Use sum(field from rows) to add up a small table.")
        where = self.condition(s.where, scope) if action != "insert" else None
        sets, seen = [], set()
        for name, at, tree in getattr(s, "sets", ()):
            if name in seen:
                raise Refused("duplicate_name", f"{name!r} is set twice.", at)
            seen.add(name)
            if name == "id" and action == "update":
                raise Refused("id_fixed", "A row keeps its ID for good. Insert a new row if you need another one.", at)
            if name in table.ways:
                raise Refused("unknown_field", f"{name!r} is a way back into {table.name}, not a field. Change the rows "
                              f"of {table.ways[name].table} that point here.", at)
            if name != "id" and name not in table.fields:
                raise self.no_field(table.name, name, ["id", *table.fields], at)
            wanted = Type("id", tables=(table.name,)) if name == "id" else table.fields[name].type
            node = self.vector(tree, wanted) if wanted.name == "vector" else None
            sets.append((name, node or self.fit(self.new_value(tree, wanted, scope), wanted, f"{table.name}.{name}")))
        return Change(action, table.name, action != "insert" and s.one, tuple(sets), where, s.at)

    def fit(self, node, type, where):
        """Makes a value fit the field it's going into, or refuses it."""
        self.one_value(node)
        if node.type == NULL:
            return node
        soft = getattr(node, "soft", "")
        if type.name == "json" and isinstance(node, Value) and soft:
            if node.type == TEXT:
                return replace(node, type=type, kind="json", value=read_text_as(node.value, type, node.at), soft="")
            if self.said_param(node):       # As it was sent, because a float loses the sign of -0.0.
                return replace(node, type=type, kind="json", value=self.params[node.said[1:]], soft="")
        node = self.meet(node, Value(type, 0, "", "", None))
        if type.name == "decimal" and node.type.name in ("int", "decimal"):
            if isinstance(node, Value) and not fits_decimal(node.value, type.places):
                raise Refused("bad_value", f"{node.said} doesn't fit {where}, which is {self.a(type)}. Hemolith doesn't "
                              "round.", node.at)
            return Turn(type, node.at, node.said, node)
        if type == INT and node.type.name == "decimal" and isinstance(node, Value) and self.said_param(node):
            raise Refused("bad_value", f"{node.said} doesn't fit {where}, which is an int.", node.at)
        if type.name == "row":
            if node.type.name in ("row", "table_and_id") and set(node.type.tables) <= set(type.tables):
                return node
            # A typed uuid has no table, so it can't say which of several it's from.
            if node.type.name == "id" and node.type.tables and set(node.type.tables) <= set(type.tables):
                return Turn(type, node.at, node.said, node)
        elif node.type.name == "row":
            self.plain(node, where)
        elif type.name == node.type.name == "vector":       # Another field's, so its zeros can't be looked for yet.
            if node.type.length == type.length:
                return Turn(type, node.at, node.said, node)
        elif node.type.name == type.name and self.comparable(node.type, type) or node.type == type:
            return node
        raise Refused("type_mismatch", f"{where} is {self.a(type)}, and {node.said!r} is {self.a(node.type)}.", node.at)

    def said_param(self, node):
        return node.said.startswith("$")

    # Table rules

    def rule(self, table, tree, at):
        """A check, which can only read its own row."""
        scope = Scope(0, Type("row", tables=(table.name,)), {}, rule=True)
        node = self.condition(tree, scope)
        for n in everything(node):
            if isinstance(n, Get) and not isinstance(n.base, Row) or isinstance(n, (Back, All)):
                raise Refused("bad_rule", f"A check reads its own row and nothing else, so it can't follow {n.said!r}.",
                              n.at)
        return node, self.said(tree)

    def starting_value(self, new, f):
        tree, where = new.default, f"The starting value of {f.name!r}"
        if isinstance(tree, t.Call) and tree.name in t.SEARCH:
            raise Refused("bad_rule", f"{where} can't come from a search, because there's no row to look in yet.", tree.at)
        if f.type.name == "vector":
            raise Refused("bad_rule", f"{where} isn't possible. A vector can't have one.", tree.at)
        if isinstance(tree, t.Call):
            if f.type.name != "timestamp":
                raise Refused("bad_rule", f"{where} can't be now(), because it's {self.a(f.type)}, not a timestamp.",
                              tree.at)
            return NOW
        if tree.kind == "null" or f.type.name == "row":
            raise Refused("bad_rule", f"{where} has to be a plain value. Leave default out, and mark the field optional "
                          "if it can be missing.", tree.at)
        try:
            node = self.fit(self.literal(tree), f.type, where)
        except Refused as error:
            raise Refused("bad_rule", error.message, tree.at) from None
        if not isinstance(node, Turn):
            return node.value
        return to_float(Fraction(node.value.value)) if f.type == FLOAT else Fraction(node.value.value)
