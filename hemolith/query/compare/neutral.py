"""Writes a tree from grammar.py in the same neutral form as neutral_tests.blood.

The form is a bracketed list with the operator first, such as (or a (and b c)). A negative number is
written as a minus and the number, because grammar.py can't tell -5 from -(5).
"""
from grammar import Error, Parser, Read


class Reader(Parser):
    """grammar.py's parser, with two changes. It gives up when a query is too deep for it, and it reads
    (a).b as a.b straight away, where the trial left that to a later step."""

    def expression(self, minimum=1):
        x = super().expression(minimum)
        names, inner = [], x
        while inner[0] == 'get':
            names.insert(0, inner[2])
            inner = inner[1]
        return ('field', (*inner[1], *names)) if inner[0] == 'field' else x

    def program(self):
        try:
            return super().program()
        except RecursionError:
            raise Error('Too deep for the sketch') from None


def text(value):
    out = value.replace('\\', '\\\\').replace("'", "\\'").replace('\n', '\\n').replace('\t', '\\t').replace('\r', '\\r')
    return f"'{out}'"


def run_of(op, x):
    """Operands of a run of and or or. Brackets inside one change nothing, so a and (b and c) is a run of three."""
    if x[0] == 'binary' and x[1] == op:
        return run_of(op, x[2]) + run_of(op, x[3])
    return [x]


def expr(x):
    kind = x[0]
    if kind == 'lit':
        return {None: 'null', True: 'true', False: 'false'}[x[1]] if x[1] is None or isinstance(x[1], bool) else (
            str(x[1]) if isinstance(x[1], int) else text(x[1]))
    if kind == 'param':
        return '$' + x[1]
    if kind == 'field':
        return '.'.join(x[1])
    if kind == 'minus':
        return f'(- {expr(x[1])})'
    if kind == 'not':
        return f'(not {expr(x[1])})'
    if kind == 'null':
        return f'({"notnull" if x[2] else "null"} {expr(x[1])})'
    if kind == 'binary':
        if x[1] in ('and', 'or'):
            return f'({x[1]} {" ".join(expr(y) for y in run_of(x[1], x))})'
        return f'({x[1]} {expr(x[2])} {expr(x[3])})'
    if kind == 'get':
        names = [x[2]]
        while x[1][0] == 'get':
            x = x[1]
            names.insert(0, x[2])
        inner = x[1]
        if inner[0] == 'field':
            return '.'.join([*inner[1], *names])
        return f'(get {expr(inner)} {".".join(names)})'
    if kind == 'star':
        return '*'
    if kind == 'total':
        return f'({x[1]} {x[3] + " " if x[3] else ""}{expr(x[2])})'
    if kind == 'local':
        _, fn, (path, alias, cond, order, limit, offset), args, how = x
        parts = [fn]
        if how:
            parts.append(how)
        if args:
            parts += [f'({" ".join(expr(a) for a in args)})'] if fn == 'list' else [expr(args[0])]
        parts.append(f'(from {".".join(path)} {alias or "_"} {maybe(cond)}{tail(order, limit, offset)})')
        return f'({" ".join(parts)})'
    raise AssertionError(x)


def maybe(x):
    return expr(x) if x else '_'


def tail(order, limit, offset):
    if not order and not limit and not offset:
        return ''
    keys = ' '.join(f'({expr(x)} {"desc" if desc else "asc"})' for x, desc in order)
    return f' ({keys}) {maybe(limit)} {maybe(offset)}'


def heading(label, x):
    """The column's name if it has one, or _ if it's named after its own text."""
    named = label.isidentifier() and not (x[0] == 'lit' and label.lower() in ('null', 'true', 'false'))
    return label if named else '_'


def source(s):
    if s[0] == 'table':
        return s[1]
    kind, table, arg = s
    extra = '' if arg is None else f' {arg if kind == "cheapest" else expr(arg)}'
    return f'({kind} {table}{extra})'


def statement(s):
    if isinstance(s, Read):
        columns = ' '.join(f'({expr(x)} {heading(label, x)})' for label, x in s.columns)
        group = ' '.join(expr(x) for x in s.group)
        return (f'(select{" distinct" if s.distinct else ""} ({columns}) {source(s.source)} {s.alias or "_"} {maybe(s.where)} '
                f'({group}) {maybe(s.having)}{tail(s.order, s.limit, s.offset)})')
    sets = ' '.join(f'({k} {expr(v)})' for k, v in s.sets.items())
    body = f'{s.table}' + (f' ({sets})' if s.action != 'delete' else '') + (f' {expr(s.where)}' if s.where else '')
    return f'({s.action}{" one" if s.exactly_one else ""} {body})'


def neutral(query):
    """The neutral form of a request, or None if grammar.py refuses it."""
    try:
        return ' '.join(statement(s) for s in Reader(query, 'select').program())
    except (Error, RecursionError):
        return None
