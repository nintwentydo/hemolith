"""Turns the text of a request into a parse tree. It knows nothing about tables or types."""
import re
from dataclasses import dataclass
from difflib import get_close_matches

from .errors import Refused
from .values import MEASURES

MOST_LEVELS = 128
MOST_NAME = 63      # bytes, and every letter in a name is one
RESERVED = set("""select from where having and or not is null true false as distinct all between unique check constraint
    references""".split())
TOTALS = ("count", "sum", "min", "max", "avg")
SMALL = ("exists", "one", "list", *TOTALS)
SEARCH = ("matches", "matches_all", "score", "distance")
ROUTES = ("paths", "reachable", "shortest", "cheapest")
TYPES = ("text", "boolean", "bytes", "json", "int", "float", "date", "time", "timestamp", "decimal", "enum", "vector")

TYPED = ("date", "time", "timestamp", "bytes", "json", "uuid")      # These can go straight before a quoted literal.

TOKEN = re.compile(r"""
    (?P<space>[ \t\r\n]+ | --[^\n]*)
  | (?P<text>'(?:[^']|'')*')
  | (?P<number>[0-9]+(?:\.[0-9]+)?(?:[eE][-+]?[0-9]+)?)
  | (?P<name>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<param>\$[A-Za-z_][A-Za-z0-9_]*)
  | (?P<mark>!=|<=|>=|[-+*/=<>.,();|])
""", re.VERBOSE)
HINTS = {"<>": "Use != for not equal.", "==": "Use one = to compare.", "!": "Use not, or != for not equal.",
         '"': "Put text in single quotes. Names need no quotes.", "'": "This text has no closing quote.",
         "$": "A parameter is $ and then a name, such as $number."}


@dataclass(frozen=True)
class Token:
    kind: str       # text, number, name, param, mark or end
    text: str
    at: int

    @property
    def word(self):
        """The token as a keyword. Quoted text is never one."""
        return self.text.lower() if self.kind in ("name", "mark") else None

    @property
    def end(self):
        return self.at + len(self.text)


# Expressions. `at` and `end` mark where each one starts and stops in the text.

@dataclass(frozen=True)
class Tree:
    at: int
    end: int


@dataclass(frozen=True)
class Literal(Tree):
    kind: str       # number, text, boolean or null
    value: object   # a number stays as text until its type is worked out


@dataclass(frozen=True)
class Param(Tree):
    name: str


@dataclass(frozen=True)
class Name(Tree):
    name: str


@dataclass(frozen=True)
class Dot(Tree):
    base: Tree
    name: str


@dataclass(frozen=True)
class Star(Tree):
    pass


@dataclass(frozen=True)
class Negative(Tree):
    value: Tree


@dataclass(frozen=True)
class Not(Tree):
    value: Tree


@dataclass(frozen=True)
class Arithmetic(Tree):
    """`first`, then (sign, value) pairs worked out from the left."""
    first: Tree
    rest: tuple


@dataclass(frozen=True)
class Compare(Tree):
    sign: str
    left: Tree
    right: Tree


@dataclass(frozen=True)
class IsNull(Tree):
    value: Tree
    wanted: bool    # False for `is not null`


@dataclass(frozen=True)
class Logic(Tree):
    word: str       # and, or
    parts: tuple


@dataclass(frozen=True)
class Small(Tree):
    """What comes after `from` inside a function: a small table and what to do with it."""
    source: Tree
    alias: str | None = None
    where: Tree | None = None
    order: tuple = ()
    limit: Tree | None = None
    offset: Tree | None = None


@dataclass(frozen=True)
class Call(Tree):
    name: str
    how: str        # '', all or distinct
    args: tuple
    small: Small | None


# Statements

@dataclass(frozen=True)
class Column:
    value: Tree
    heading: str
    at: int


@dataclass(frozen=True)
class Source(Tree):
    kind: str       # table, or the name of a graph source
    table: str
    table_at: int
    extra: Tree | None = None


@dataclass(frozen=True)
class Select(Tree):
    distinct: bool
    columns: tuple
    source: Source
    alias: str | None
    alias_at: int
    where: Tree | None
    group: tuple
    having: Tree | None
    order: tuple    # (expression, whether it's desc)
    limit: Tree | None
    offset: Tree | None


@dataclass(frozen=True)
class Insert(Tree):
    table: str
    table_at: int
    sets: tuple     # (field, where it is, expression)


@dataclass(frozen=True)
class Update(Tree):
    table: str
    table_at: int
    one: bool
    sets: tuple
    where: Tree


@dataclass(frozen=True)
class Delete(Tree):
    table: str
    table_at: int
    one: bool
    where: Tree


@dataclass(frozen=True)
class NewField:
    name: str
    at: int
    type: str       # a type word, or `references`
    details: tuple  # places, choices, tables, or a length and a measure
    type_at: int
    optional: bool
    unique: bool
    default: Tree | None
    checks: tuple   # none, or one
    inverse: str | None
    inverse_at: int
    on_delete: str | None
    on_delete_at: int


@dataclass(frozen=True)
class NewEnds:
    a: str
    b: str
    both_ways: bool
    inverse: str | None
    inverse_at: int
    at: int


@dataclass(frozen=True)
class Create(Tree):
    table: str
    table_at: int
    fields: tuple
    uniques: tuple  # (names, where)
    checks: tuple
    ends: tuple
    named: tuple = ()      # (the field it's named by, where)


@dataclass(frozen=True)
class CreateIndex(Tree):
    name: str | None
    name_at: int
    table: str
    table_at: int
    fields: tuple
    down: tuple = ()    # the ones that are desc
    text: bool = False      # for searching the words of one field


def depth(tree):
    """How many levels an expression has. A field, a parameter or a literal is one. Brackets and dots add none."""
    match tree:
        case Dot():
            while isinstance(tree, Dot):
                tree = tree.base
            return depth(tree)
        case Arithmetic():      # `1 + 1 + 1` is a sum inside a sum.
            found = depth(tree.first)
            for _, value in tree.rest:
                found = max(found, depth(value)) + 1
            return found
        case Star():
            return 0
        case Negative() | Not() | IsNull():
            inside = [tree.value]
        case Compare():
            inside = [tree.left, tree.right]
        case Logic():           # A run of `and` is one level, however long.
            inside = tree.parts
        case Call():
            inside = [*tree.args, *([tree.small] if tree.small else [])]
        case Small():           # Part of the call around it.
            return max(map(depth, [tree.source, *([tree.where] if tree.where else []), *(value for value, _ in tree.order)]))
        case _:
            return 1
    return 1 + max(map(depth, inside), default=0)


def one_run(word, parts):
    """`a and (b and c)` is `a and b and c`, so the brackets go."""
    return tuple(q for p in parts for q in (p.parts if isinstance(p, Logic) and p.word == word else (p,)))


def one_sum(first, rest):
    """`(a - b) - c` is `a - b - c`, so the brackets go. In `a - (b - c)` they matter, and in `(a - b) * c`."""
    if isinstance(first, Arithmetic) and (first.rest[0][0] in "+-") == (rest[0][0] in "+-"):
        return first.first, first.rest + rest
    return first, rest


def tokens(text):
    at, found = 0, []
    while at < len(text):
        match = TOKEN.match(text, at)
        if not match:
            hint = HINTS.get(text[at:at + 2]) or HINTS.get(text[at]) or "Names use plain letters, digits and _."
            raise Refused("syntax", f"Can't read {text[at:at + 10]!r}. {hint}", at)
        if match.lastgroup != "space":
            if found and found[-1].kind == "number" and found[-1].end == at and match.lastgroup in ("name", "number"):
                raise Refused("syntax", "A number can't run into a name. Write numbers like 12, 12.50 or 1e3.", at)
            if match.lastgroup == "number" and re.match("0[0-9]", match[0]):
                raise Refused("syntax", "A number can't start with extra zeros. Write 7, not 007.", at)
            if match.lastgroup in ("name", "param") and len(match[0].lstrip("$")) > MOST_NAME:
                raise Refused("long_name", f"A name can have {MOST_NAME} letters, and this one has more.", at)
            found.append(Token(match.lastgroup, match[0], at))
        at = match.end()
    return [*found, Token("end", "", len(text))]


def check_unicode(text):
    for at, c in enumerate(text):
        if "\ud800" <= c <= "\udfff":
            raise Refused("syntax", "The request holds half of a character pair, so it isn't valid Unicode.", at)


class Parser:
    def __init__(self, text):
        check_unicode(text)
        self.text, self.tokens, self.pos, self.levels = text, tokens(text), 0, 0

    # Small steps

    @property
    def now(self):
        return self.tokens[self.pos]

    def ahead(self, n=1):
        return self.tokens[min(self.pos + n, len(self.tokens) - 1)]

    @property
    def last_end(self):
        return self.tokens[self.pos - 1].end

    def take(self):
        token = self.now
        if token.kind != "end":
            self.pos += 1
        return token

    def eat(self, *words):
        """Takes these words if they come next, and says whether it did."""
        if all(self.ahead(i).word == word for i, word in enumerate(words)):
            self.pos += len(words)
            return True
        return False

    def need(self, *words):
        for word in words:
            if not self.eat(word):
                self.fail(f"Expected {word!r} here.")

    def fail(self, message, at=None):
        if self.now.word == "take":
            message = "Say limit 10 to keep the first ten rows."
        near = f" near {self.now.text!r}" if self.now.text else " at the end"
        raise Refused("syntax", f"Can't read this request{near}. {message}", self.now.at if at is None else at)

    def name(self, what="a name"):
        if self.now.kind != "name" or self.now.word in RESERVED:
            self.fail(f"Expected {what} here.")
        return self.take()

    def new_name(self, what):
        """A name somebody is choosing, so a reserved word gets its own error."""
        if self.now.kind == "name" and self.now.word in RESERVED:
            raise Refused("reserved_name", f"{self.now.text!r} is a word the language uses, so it can't name {what}.",
                          self.now.at)
        return self.name(what)

    def deeper(self, at):
        self.levels += 1
        if self.levels > MOST_LEVELS:
            raise Refused("too_deep", f"This is nested more than {MOST_LEVELS} levels deep.", at)

    def several(self, one):
        found = [one()]
        while self.eat(","):
            found.append(one())
        return tuple(found)

    # Expressions, loosest first

    def expression(self):
        value = self.logic("or", lambda: self.logic("and", self.negation))
        if not self.levels and depth(value) > MOST_LEVELS:
            raise Refused("too_deep", f"This is more than {MOST_LEVELS} levels deep. Each sum counts as one, so add up "
                          "a long list with sum.", value.at)
        return value

    def logic(self, word, part):
        at, parts = self.now.at, [part()]
        while self.eat(word):
            parts.append(part())
        return parts[0] if len(parts) == 1 else Logic(at, self.last_end, word, one_run(word, parts))

    def negation(self):
        at = self.now.at
        if not self.eat("not"):
            return self.comparison()
        self.deeper(at)
        value = self.negation()
        self.levels -= 1
        return Not(at, self.last_end, value)

    def comparison(self):
        at, left = self.now.at, self.sum()
        found = None
        while self.now.word in ("=", "!=", "<", "<=", ">", ">=", "is"):
            if found:
                self.fail("Comparisons can't be chained. Join them with and, or use brackets.")
            sign = self.take().word
            if sign == "<" and self.now.word == ">" and self.now.at == self.last_end:
                self.fail(HINTS["<>"])
            if sign == "=" and self.now.word == "=":
                self.fail(HINTS["=="])
            if sign == "is":
                wanted = not self.eat("not")
                self.need("null")
                found = IsNull(at, self.last_end, left, wanted)
            else:
                right = self.sum()
                found = Compare(at, self.last_end, sign, left, right)
        return found or left

    def sum(self):
        return self.arithmetic(("+", "-"), lambda: self.arithmetic(("*", "/"), self.signed))

    def arithmetic(self, signs, part):
        at, first, rest = self.now.at, part(), []
        while self.now.word in signs:
            sign = self.take().word
            rest.append((sign, part()))
        return Arithmetic(at, self.last_end, *one_sum(first, tuple(rest))) if rest else first

    def signed(self):
        at = self.now.at
        if not self.eat("-"):
            return self.dots()
        if self.now.kind == "number":
            number = self.take()
            return Literal(at, self.last_end, "number", "-" + number.text)
        self.deeper(at)
        value = self.signed()
        self.levels -= 1
        return Negative(at, self.last_end, value)

    def dots(self):
        at, value = self.now.at, self.simple()
        while self.now.word == ".":
            if not (isinstance(value, (Name, Dot)) or isinstance(value, Call) and value.name == "one"):
                self.fail("A dot follows one row, so it can only come after a field or one(…).")
            self.take()
            value = Dot(at, self.now.end, value, self.name("a field name").text)
        return value

    def simple(self):
        token = self.now
        if token.kind == "number":
            self.take()
            return Literal(token.at, token.end, "number", token.text)
        if token.kind == "text":
            self.take()
            return Literal(token.at, token.end, "text", token.text[1:-1].replace("''", "'"))
        if token.word in TYPED and self.ahead().kind == "text":
            self.take()
            return Literal(token.at, self.now.end, token.word, self.simple().value)
        if token.kind == "param":
            self.take()
            return Param(token.at, token.end, token.text[1:])
        if token.word in ("null", "true", "false"):
            self.take()
            kind = "null" if token.word == "null" else "boolean"
            return Literal(token.at, token.end, kind, {"null": None, "true": True, "false": False}[token.word])
        if self.eat("("):
            self.deeper(token.at)
            value = self.expression()
            self.need(")")
            self.levels -= 1
            return value
        if token.kind == "name" and self.ahead().word == "(" and token.word not in RESERVED:
            return self.call()
        if token.word == "select":
            self.fail("A select can't go inside another one. Use exists, count, sum, list or one with a small table.")
        if token.word == "*":
            self.fail("Name the fields you want. Only count(*) takes a star.")
        name = self.name("a field, a value or a function")
        return Name(name.at, name.end, name.text)

    def call(self):
        name = self.take()
        self.need("(")
        self.deeper(name.at)
        function, how, args, small = name.word, "", (), None
        if function in ("exists", "one"):
            small = self.small(function)
        elif function in SMALL:
            if self.now.word in ("all", "distinct"):
                how = self.take().word
            at = self.now.at
            if function == "count" and not how and self.eat("*"):
                args = (Star(at, at + 1),)
            elif function == "list":
                args = self.several(self.expression)
            else:
                args = (self.expression(),)
            if self.eat("from"):
                small = self.small(function)
            elif function == "count" and self.now.word in ("where", "as"):
                if isinstance(args[0], Star):
                    self.fail("Say which rows to count, as in count(* from orders where …).")
                small = self.small(function, args[0])
                args = (Star(at, at + 1),)
            elif function == "list":
                self.fail("A list needs a small table, as in list(name from friends).")
        elif function in SEARCH:
            field = self.expression()
            self.need(",")
            args = field, self.expression()
        elif self.now.word != ")":
            args = self.several(self.expression)
        self.need(")")
        self.levels -= 1
        return Call(name.at, self.last_end, function, how, args, small)

    def small_table(self):
        """Where a function takes a table or a small table, only a name fits, or names joined by dots."""
        if self.now.kind == "name" and self.ahead().word == "(" and self.now.word not in RESERVED:
            if self.now.word in ROUTES:
                raise Refused("unsupported", f"{self.now.text}(…) only works straight after the main from.", self.now.at)
            raise Refused("unknown_function", f"{self.now.text}(…) can't go where a small table goes. Name the table or the way back.", self.now.at)
        name = self.name("a table or a small table")
        value = Name(name.at, name.end, name.text)
        while self.eat("."):
            value = Dot(name.at, self.now.end, value, self.name("a field name").text)
        return value

    def small(self, function, source=None):
        source = source or self.small_table()
        base = source
        while isinstance(base, Dot):
            base = base.base
        if not isinstance(base, Name):
            self.fail(f"{function}(… where …) takes a table or a small table by name.", source.at)
        alias = self.new_name("a row").text if self.eat("as") else None
        where = self.expression() if self.eat("where") else None
        if function == "list":
            return Small(source.at, self.last_end, source, alias, where, *self.tail())
        if self.now.word in ("order", "limit", "offset"):
            self.fail(f"Only list takes order by, limit and offset. {function} looks at every match.")
        return Small(source.at, self.last_end, source, alias, where)

    def tail(self):
        order = self.several(self.sort_key) if self.eat("order", "by") else ()
        limit = self.count_or_param("limit") if self.eat("limit") else None
        offset = self.count_or_param("offset") if self.eat("offset") else None
        return order, limit, offset

    def sort_key(self):
        value = self.expression()
        down = self.eat("desc")
        if not down:
            self.eat("asc")
        return value, down

    def count_or_param(self, what):
        at, sign = self.now.at, self.eat("-")
        token = self.now
        if token.kind == "number":
            self.take()
            return Literal(at, token.end, "number", ("-" if sign else "") + token.text)
        if token.kind == "param" and not sign:
            self.take()
            return Param(token.at, token.end, token.text[1:])
        self.fail(f"{what} takes a whole number or a parameter.")

    # Statements

    def request(self):
        found = []
        while self.now.kind != "end":
            found.append(self.statement())
            if self.now.kind != "end":
                self.need(";")
        if not found:
            self.fail("There's nothing to run.")
        return found

    def statement(self):
        choices = {"select": self.select, "insert": self.insert, "update": self.update, "delete": self.delete,
                   "create": self.create}
        if self.now.word in ("alter", "drop") or self.now.word == "create" and self.ahead().word == "type":
            from .structure_text import statement       # It uses the classes above, so it can't be read any sooner.
            return statement(self)
        if self.now.word not in choices:
            self.fail("Start with select, insert, update, delete, create, alter or drop.")
        return choices[self.now.word]()

    def select(self):
        at = self.take().at
        distinct = self.eat("distinct")
        columns = self.several(self.column)
        self.need("from")
        source, alias, alias_at = self.source(), None, 0
        if self.eat("as"):
            alias_at, alias = self.now.at, self.new_name("a row").text
        where = self.expression() if self.eat("where") else None
        group = self.several(self.expression) if self.eat("group", "by") else ()
        having = self.expression() if self.eat("having") else None
        order, limit, offset = self.tail()
        return Select(at, self.last_end, distinct, columns, source, alias, alias_at, where, group, having, order,
                      limit, offset)

    def column(self):
        at, first = self.now.at, self.pos
        value = self.expression()
        last = self.tokens[self.pos - 1]
        ends_in_name = isinstance(value, (Name, Dot)) and last.kind == "name"
        heading = last.text if ends_in_name else self.text[self.tokens[first].at:last.end]
        if self.eat("as"):
            at, heading = self.now.at, self.new_name("a column").text
        return Column(value, heading, at)

    def source(self):
        name = self.name("a table")
        if not self.eat("("):
            return Source(name.at, name.end, "table", name.text, name.at)
        if name.word not in ROUTES:
            close = get_close_matches(name.word, ROUTES, 1)
            tip = f"Did you mean {close[0]!r}?" if close else f"Choose from {', '.join(ROUTES)}."
            raise Refused("unknown_function", f"There's no graph source called {name.text!r}. {tip}", name.at)
        table, extra = self.name("a table"), None
        if self.now.word == "where":
            self.fail("Links can't be filtered before a search yet. Filter the routes after it.")
        if name.word == "paths":
            self.need(",")
            extra = self.count_or_param("The number of steps")
        elif name.word == "cheapest":
            self.need(",")
            field = self.name("a cost field")
            extra = Name(field.at, field.end, field.text)
        self.need(")")
        return Source(name.at, self.last_end, name.word, table.text, table.at, extra)

    def sets(self):
        def one():
            field = self.name("a field")
            self.need("=")
            return field.text, field.at, self.expression()
        self.need("set")
        return self.several(one)

    def insert(self):
        at = self.take().at
        self.need("into")
        table = self.name("a table")
        return Insert(at, self.last_end, table.text, table.at, self.sets())

    def update(self):
        at, one = self.take().at, self.now.word == "one"
        if self.ahead().word == "set":      # `update one set …` is a table called `one`, unless the table is `set`.
            one = one and self.ahead(2).word == "set" and self.ahead(3).kind == "name"
        if one:
            self.take()
        table = self.name("a table")
        sets = self.sets()
        return Update(at, self.last_end, table.text, table.at, one, sets, self.needed_where("update"))

    def delete(self):
        at, one = self.take().at, self.eat("one")
        self.need("from")
        table = self.name("a table")
        return Delete(at, self.last_end, table.text, table.at, one, self.needed_where("delete"))

    def needed_where(self, action):
        if self.now.kind == "end" or self.now.word == ";":
            raise Refused("needs_where", f"This {action} has no where. Say where true if you mean every row.",
                          self.now.at)
        self.need("where")
        return self.expression()

    # Tables

    def create(self):
        at = self.take().at
        if self.eat("index"):
            return self.index(at)
        if self.eat("text", "index"):
            return self.index(at, text=True)
        self.need("table")
        table = self.new_name("a table")
        self.need("(")
        fields, uniques, checks, ends, named = [], [], [], [], []
        while True:
            start, word, after = self.now.at, self.now.word, self.ahead().word
            if word == "unique":
                self.take()
                uniques.append((self.names(), start))
            elif word == "index" and after == "(":
                self.fail("An index goes on its own, as in create index on Order (customer).")
            elif word == "check":
                checks.append(self.check())
            elif word in ("from", "between"):
                ends.append(self.ends())
            elif word == "named" and after == "by" and self.ahead(2).kind == "name":
                self.take(), self.take()
                named.append((self.name("a field").text, start))
            elif word == "constraint":
                self.fail("A rule can't have a name yet.")
            else:
                fields.append(self.field())
            if not self.eat(","):
                break
        self.need(")")
        if not fields:
            self.fail("A table needs at least one field.", table.at)
        return Create(at, self.last_end, table.text, table.at, tuple(fields), tuple(uniques), tuple(checks),
                      tuple(ends), tuple(named))

    def index(self, at, text=False):
        name, name_at = None, self.now.at
        if self.now.word != "on" or self.ahead(2).word != "(":     # so an index or a table can be called `on`
            name = self.new_name("an index").text
        self.need("on")
        table = self.name("a table")
        if text:
            fields, down = self.one_text_field(table), ()
        else:
            fields, down = self.index_fields()
        return CreateIndex(at, self.last_end, name, name_at, table.text, table.at, fields, down, text)

    def one_text_field(self, table):
        fields = self.names()
        if len(fields) > 1:
            self.fail("A text index covers one field. Make another one for the other field.", table.at)
        return fields

    def index_fields(self):
        """The fields of an index, and which of them are desc."""
        self.need("(")
        found = self.several(self.index_field)
        self.need(")")
        return tuple(name for name, _ in found), tuple(name for name, down in found if down)

    def index_field(self):
        name, down = self.name("a field").text, self.eat("desc")
        if not down:
            self.eat("asc")
        return name, down

    def names(self):
        self.need("(")
        found = self.several(lambda: self.name("a field").text)
        self.need(")")
        return found

    def check(self):
        at = self.take().at
        self.need("(")
        value = self.expression()
        self.need(")")
        return value, at

    def ends(self):
        start, inverse, inverse_at = self.take(), None, 0
        both = start.word == "between"
        a = self.name("a field")
        self.need("and" if both else "to")
        b = self.name("a field")
        if both and self.eat("inverse"):
            inverse_at, inverse = self.now.at, self.new_name("the way back").text
        return NewEnds(a.text, b.text, both, inverse, inverse_at, start.at)

    def field(self):
        name = self.new_name("a field")
        type_at = self.now.at
        type, details = self.type()
        seen = {}
        while self.now.kind == "name":
            token = self.now
            delete = token.word == "on" and self.ahead().word == "delete"
            if token.word in seen:
                tip = " Put any others after a comma, as rules of the table." if token.word == "check" else ""
                raise Refused("bad_field_option", f"{name.text!r} already has {'on delete' if delete else token.word}."
                              + tip, token.at)
            if type != "references" and (delete or token.word == "inverse"):
                raise Refused("bad_field_option", f"Only a reference can have {'on delete' if delete else 'inverse'}.",
                              token.at)
            if token.word == "check":
                seen["check"] = self.check()
            elif token.word in ("optional", "unique"):
                self.take()
                seen[token.word] = True
            elif token.word == "default":
                self.take()
                seen["default"] = self.starting_value()
            elif token.word == "inverse":
                self.take()
                seen["inverse_at"] = self.now.at
                seen["inverse"] = self.new_name("the way back").text
            elif token.word == "on":
                self.take()
                self.need("delete")
                seen["on"], seen["on_at"] = self.delete_rule(), token.at
            else:
                self.fail("After a type, use optional, unique, default or check. A reference also takes inverse and "
                          "on delete.")
        return NewField(name.text, name.at, type, details, type_at, "optional" in seen, "unique" in seen,
                        seen.get("default"), (seen["check"],) if "check" in seen else (), seen.get("inverse"),
                        seen.get("inverse_at", 0), seen.get("on"), seen.get("on_at", 0))

    def delete_rule(self):
        for words in (("restrict",), ("cascade",), ("set", "null")):
            if self.eat(*words):
                return " ".join(words)
        self.fail("Use on delete restrict, on delete cascade or on delete set null.")

    def type(self):
        token = self.now
        if token.kind != "name":
            self.fail("Expected a type here.")
        word = self.take().word
        if word == "references":
            tables = [self.name("a table")]
            while self.eat("|"):
                tables.append(self.name("a table"))
            return word, tuple((t.text, t.at) for t in tables)
        if word not in TYPES and word not in RESERVED:
            return "named", ((token.text, token.at),)       # An enum type, if there's one with this name.
        if word not in TYPES:
            self.fail(no_type(token.text), token.at)
        if word == "decimal":
            if self.now.word != "(":
                self.fail("Say how many places, as in decimal(2).")
            self.need("(")
            places = self.take()
            if places.kind != "number" or "." in places.text:
                self.fail("Say how many places, as in decimal(2).", places.at)
            self.need(")")
            return word, (places.text, places.at)
        if word == "enum":
            self.need("(")
            choices = self.several(self.choice)
            self.need(")")
            return word, choices
        if word == "vector":
            return word, self.vector()
        return word, ()

    def vector(self):
        """The length of a vector, and how to measure from it."""
        said = "Say how many numbers, as in vector(384), and perhaps how to measure, as in vector(384, dot)."
        if self.now.word != "(":
            self.fail(said)
        self.need("(")
        length, measure = self.take(), "cosine"
        if length.kind != "number" or "." in length.text:
            self.fail(said, length.at)
        if self.eat(","):
            measure = self.now.word
            if self.now.kind != "name" or measure not in MEASURES:
                self.fail(f"A vector is measured by {', '.join(MEASURES)}.")
            self.take()
        self.need(")")
        return length.text, length.at, measure

    def choice(self):
        token = self.take()
        if token.kind != "text":
            self.fail("List the choices in quotes, as in enum('open', 'paid').", token.at)
        return token.text[1:-1].replace("''", "'"), token.at

    def starting_value(self):
        at = self.now.at
        if self.now.kind == "name" and self.now.word == "now" and self.ahead().word == "(":
            self.take()
            self.need("(", ")")
            return Call(at, self.last_end, "now", "", (), None)
        if self.now.word in SEARCH and self.ahead().word == "(":        # The checker says why it can't work.
            return self.call()
        if self.now.word == "-" and self.ahead().kind == "number":
            self.take()
            number = self.take()
            return Literal(at, number.end, "number", "-" + number.text)
        if (self.now.kind in ("number", "text") or self.now.word in ("true", "false", "null")
                or self.now.word in TYPED and self.ahead().kind == "text"):
            return self.simple()
        self.fail("A starting value is a literal, or now() for a timestamp.")


def no_type(name, own=()):
    word = name.lower()
    close = get_close_matches({"integer": "int", "bigint": "int", "bool": "boolean", "varchar": "text",
                               "string": "text"}.get(word, word), (*TYPES, *own), 1)
    tip = f"Did you mean {close[0]!r}?" if close else f"Choose from {', '.join((*TYPES, *own))}."
    return f"There's no type called {name!r}. {tip}"


def parse(text):
    """Reads a whole request and gives its statements."""
    return Parser(text).request()
