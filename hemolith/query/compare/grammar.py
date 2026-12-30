"""Two deliberately separate clause orders over the same expressions, sources and writes."""
from dataclasses import dataclass
import re


class Error(Exception):
    """A query the sketch refuses."""


@dataclass
class Read:
    source: tuple
    alias: str | None
    where: tuple | None
    group: list
    columns: list
    distinct: bool
    having: tuple | None
    order: list
    limit: tuple | None
    offset: tuple | None


@dataclass
class Write:
    action: str
    exactly_one: bool
    table: str
    sets: dict
    where: tuple | None


TOKEN = re.compile(r"""\s+|--[^\n]*|'(?:''|[^'])*'|\$?[a-zA-Z_]\w*|[0-9]+|!=|<>|>=|<=|[-+*/=<>.,();]""")
PRECEDENCE = {'or': 1, 'and': 2, '=': 3, '<>': 3, '!=': 3, '<': 3, '>': 3,
              '<=': 3, '>=': 3, 'is': 3, '+': 4, '-': 4, '*': 5, '/': 5}
TOTALS = ('count', 'sum', 'min', 'max', 'avg')
PATHS = ('reachable', 'paths', 'shortest', 'cheapest')


def tokens(text):
    i = 0
    while i < len(text):
        m = TOKEN.match(text, i)
        if not m:
            line = text.count('\n', 0, i) + 1
            raise Error(f"line {line}, can't read {text[i:i+15]!r}. Put text in single quotes.")
        word = m[0]
        if not word.isspace() and not word.startswith('--'):
            yield word, i
        i = m.end()
    yield '', len(text)


class Parser:
    def __init__(self, text, style):
        if style not in ('select', 'from'):
            raise ValueError(style)
        self.text, self.style = text, style
        self.words = list(tokens(text))
        self.pos = 0

    def word(self):
        return self.words[self.pos][0].lower()

    def error(self, message):
        word, pos = self.words[self.pos]
        if word.lower() == 'take':
            message = "Use limit 10 to keep the first ten rows."
        line = self.text.count('\n', 0, pos) + 1
        column = pos - self.text.rfind('\n', 0, pos)
        raise Error(f"line {line}, column {column} near {word or 'the end'!r}. {message}")

    def pop(self):
        word = self.words[self.pos][0]
        if not word:
            self.error("The query ends early.")
        self.pos += 1
        return word

    def eat(self, word):
        if self.word() == word:
            self.pop()
            return True
        return False

    def need(self, word):
        if not self.eat(word):
            self.error(f"Expected {word!r} here.")

    def name(self):
        if not self.word().isidentifier():
            self.error("Expected a name.")
        return self.pop()

    def path(self):
        names = [self.name()]
        while self.eat('.'):
            names.append(self.name())
        return tuple(names)

    def expression(self, minimum=1):
        if self.eat('not'):
            left = ('not', self.expression(3))
        elif self.eat('-'):
            left = ('minus', self.expression(6))
        elif self.eat('('):
            left = self.expression()
            self.need(')')
        elif self.word().startswith('$'):
            left = ('param', self.pop()[1:])
        elif self.word().startswith("'"):
            left = ('lit', self.pop()[1:-1].replace("''", "'"))
        elif self.word().isdecimal():
            if len(self.word()) > 19:
                self.error("That integer is too large.")
            left = ('lit', int(self.pop()))
        elif self.word() in ('null', 'true', 'false'):
            left = ('lit', {'null': None, 'true': True, 'false': False}[self.pop().lower()])
        else:
            name = self.path()
            if len(name) == 1 and self.eat('('):
                left = self.function(name[0].lower())
                self.need(')')
            else:
                left = ('field', name)
        while self.eat('.'):
            left = ('get', left, self.name())
        while (p := PRECEDENCE.get(self.word(), 0)) >= minimum:
            op = self.pop().lower()
            if op == 'is':
                neg = self.eat('not')
                self.need('null')
                left = ('null', left, neg)
            else:
                left = ('binary', op, left, self.expression(p + 1))
        return left

    def function(self, fn):
        if fn in ('exists', 'one'):
            return ('local', fn, self.local(), (), '')
        if fn not in (*TOTALS, 'list'):
            self.error(f"Unknown function {fn!r}.")
        how = self.pop().lower() if self.word() in ('all', 'distinct') else ''
        args = [('star',) if self.eat('*') else self.expression()]
        if fn == 'list':
            while self.eat(','):
                args.append(self.expression())
        if self.eat('from'):
            return ('local', fn, self.local(), tuple(args), how)
        if fn == 'count' and args[0][0] == 'field' and self.word() == 'where':
            return ('local', fn, self.local(args[0][1]), (('star',),), how)
        if fn == 'list':
            self.error("Give the list a source, e.g. list(name from friends).")
        return ('total', fn, args[0], how)

    def local(self, path=None):
        path = path or self.path()
        alias = self.name() if self.eat('as') else None
        cond = self.expression() if self.eat('where') else None
        order, limit, offset = self.tail()
        return path, alias, cond, tuple(order), limit, offset

    def tail(self):
        order = []
        if self.eat('order'):
            self.need('by')
            while True:
                x = self.expression()
                desc = self.eat('desc')
                if not desc:
                    self.eat('asc')
                order.append((x, desc))
                if not self.eat(','):
                    break
        limit = self.expression() if self.eat('limit') else None
        offset = self.expression() if self.eat('offset') else None
        return order, limit, offset

    def columns(self):
        self.need('select')
        distinct = self.eat('distinct')
        columns = []
        while True:
            begin = self.words[self.pos][1]
            x = self.expression()
            label = self.text[begin:self.words[self.pos - 1][1] + len(self.words[self.pos - 1][0])]
            if x[0] == 'field':
                label = x[1][-1]
            if self.eat('as'):
                label = self.name()
            if any(n == label for n, _ in columns):
                self.error(f"Two columns are called {label!r}. Give one a different name with as.")
            columns.append((label, x))
            if not self.eat(','):
                return distinct, columns

    def source(self):
        table = self.name()
        if not self.eat('('):
            return ('table', table)
        kind = table.lower()
        if kind not in PATHS:
            self.error(f"Unknown source {table!r}. Choose a table or one of {', '.join(PATHS)}.")
        table = self.name()
        arg = None
        if kind == 'paths':
            self.need(',')
            arg = self.expression()
        if kind == 'cheapest':
            self.need(',')
            arg = self.name()
        self.need(')')
        return kind, table, arg

    def read(self):
        if self.style == 'select':
            distinct, columns = self.columns()
        self.need('from')
        source = self.source()
        alias = self.name() if self.eat('as') else None
        cond = self.expression() if self.eat('where') else None
        group = []
        if self.eat('group'):
            self.need('by')
            group.append(self.expression())
            while self.eat(','):
                group.append(self.expression())
        if self.style == 'from':
            distinct, columns = self.columns()
            having = self.expression() if self.eat('where') else None
        else:
            having = self.expression() if self.eat('having') else None
        return Read(source, alias, cond, group, columns, distinct, having, *self.tail())

    def write(self):
        action = self.pop().lower()
        exactly_one = action != 'insert' and self.eat('one')
        if action == 'insert':
            self.need('into')
        if action == 'delete':
            self.need('from')
        table, sets, where = self.name(), {}, None
        if action != 'delete':
            self.need('set')
            while True:
                key = self.name()
                if key in sets:
                    self.error(f"{key!r} is assigned twice.")
                self.need('=')
                sets[key] = self.expression()
                if not self.eat(','):
                    break
        if action != 'insert':
            if not self.eat('where'):
                self.error(f"A {action} needs where. Use where true if you mean every row.")
            where = self.expression()
        return Write(action, exactly_one, table, sets, where)

    def program(self):
        statements = []
        while self.word():
            if self.word() in ('insert', 'update', 'delete'):
                statements.append(self.write())
            elif self.word() == self.style:
                statements.append(self.read())
            else:
                self.error(f"Start a query with {self.style}, or use insert, update or delete.")
            if self.word() and not self.eat(';'):
                self.error("Unexpected word. Check the clause order or separate statements with ;")
        if not statements:
            self.error("Enter a query.")
        return statements
