"""Makes the cases that compare_tests.blood checks Hemolith's parser against.

    python3 cases.py write                     rewrite the committed files
    python3 cases.py run --count 20000 --seed 7   check a bigger, fresh set and leave no files behind

There are seven files, and nothing in them comes from Hemolith:

reads.txt     A query and the tree grammar.py reads from it, or ! if it refuses. See README.md.
structure.txt A create, alter or drop and the tree it was made from. grammar.py has none of these.
headings.txt  A query, its tree and what each of its columns is called, or ! if two are called the same.
deep.txt      A request with an expression at a depth limit or just over, its tree or !, and its depth.
values.txt    An expression and what SQLite makes of it for five rows, nulls included.
mended.txt    An expression that Hemolith refuses and SQLite reads, and what SQLite makes of it.
literals.txt  A number, date, time, timestamp, JSON, bytes or row ID, and what Python makes of it.
"""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
from datetime import date
from pathlib import Path
from random import Random
import re
import sqlite3
import struct
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
from neutral import neutral  # noqa: E402

ROOT = HERE.parents[2]
# grammar.py takes several calls of its own for each level.
sys.setrecursionlimit(10_000)
OR, AND, NOT, COMPARE, ADD, MULTIPLY, NEGATE, WHOLE = range(1, 9)
# Many of these are keywords somewhere else in the language. None is reserved, so all are names.
NAMES = ('a b c cost name origin weight Shipment Order x1 _y order group limit offset count date end first one set list on by '
         'text desc asc data type sum exists now table json').split()
FUNCTIONS = 'count sum min max avg'.split()
# More keywords that aren't reserved, from the structure commands.
MORE_NAMES = NAMES + ('column to optional inverse default index add drop alter rename restrict cascade with enum int decimal create '
                      'named value').split()
# A type can't have some of those names, because they mean something else after a field's name.
TYPE_NAMES = [n for n in MORE_NAMES if n not in 'text date json enum int decimal optional default inverse on by set'.split()] + ['Status', 'txt']
# What a value of an enum looks like in a request, and in the tree.
TEXTS = [("'a'", "'a'"), ("'A'", "'A'"), ("''", "''"), ("'it''s'", r"'it\'s'"), ("'é ☃'", "'é ☃'")]


# Hemolith's limit on levels, and on how many brackets, calls, nots and minus signs are around something.
MOST = 128


def places():
    """Every place in an expression that can hold another one, marked @. With each comes the tree, how
    tightly the inside has to hold, how tightly the whole holds, and how many brackets it adds."""
    out = [('not @', '(not @)', NOT, NOT, 1), ('- @', '(- @)', NEGATE, NEGATE, 1),
           ('@ is null', '(null @)', ADD, COMPARE, 0), ('@ is not null', '(notnull @)', ADD, COMPARE, 0)]
    for signs, level in (('+ -', ADD), ('* /', MULTIPLY)):
        for s in signs.split():
            out += [(f'@ {s} a', f'({s} @ a)', level, level, 0), (f'a {s} @', f'({s} a @)', level + 1, level, 0)]
    for s in '= != < <= > >='.split():
        out += [(f'@ {s} a', f'({s} @ a)', ADD, COMPARE, 0), (f'a {s} @', f'({s} a @)', ADD, COMPARE, 0)]
    for s, level in (('and', AND), ('or', OR)):
        out += [(f'{x} {s} {y}', f'({s} {x} {y})', level + 1, level, 0) for x, y in ('@a', 'a@')]
        out.append((f'a {s} @ {s} b', f'({s} a @ b)', level + 1, level, 0))
    calls = [('exists(t where @)', '(exists (from t _ @))'), ('one(t where @)', '(one (from t _ @))'),
             ('one(t where @).z', '(get (one (from t _ @)) z)'), ('count(* from t where @)', '(count * (from t _ @))'),
             ('count(* from t order by @)', '(count * (from t _ _ ((@ asc)) _ _))'), ('count(t where @)', '(count * (from t _ @))'),
             ('count(distinct t where @)', '(count distinct * (from t _ @))'), ('sum(a from t where @)', '(sum a (from t _ @))'),
             ('min(a from t order by b, @ desc)', '(min a (from t _ _ ((b asc) (@ desc)) _ _))'),
             ('max(distinct a from t as s where @ limit 1)', '(max distinct a (from t s @ () 1 _))'),
             ('list(@ from t)', '(list (@) (from t _ _))'), ('list(a, @, b from t)', '(list (a @ b) (from t _ _))'),
             ('list(a from t where @ order by b)', '(list (a) (from t _ @ ((b asc)) _ _))'),
             ('list(distinct a from t order by @, b)', '(list distinct (a) (from t _ _ ((@ asc) (b asc)) _ _))')]
    for fn in FUNCTIONS:
        calls += [(f'{fn}(@)', f'({fn} @)'), (f'{fn}(all @)', f'({fn} all @)'), (f'{fn}(@ from t where a)', f'({fn} @ (from t _ a))')]
    return out + [(text, tree, OR, WHOLE, 1) for text, tree in calls]


PLACES = places()
# Every place outside an expression that can hold one.
CLAUSES = [
    ('select @ from T', '(select ((@ _)) T _ _ () _)'),
    ('select b, @ from T', '(select ((b b) (@ _)) T _ _ () _)'),
    ('select b from T where @', '(select ((b b)) T _ @ () _)'),
    ('select b from T group by b, @', '(select ((b b)) T _ _ (b @) _)'),
    ('select b from T having @', '(select ((b b)) T _ _ () @)'),
    ('select b from T order by @ desc, b', '(select ((b b)) T _ _ () _ ((@ desc) (b asc)) _ _)'),
    ('insert into T set a = @, b = 1', '(insert T ((a @) (b 1)))'),
    ('update T set b = 1, a = @ where b', '(update T ((b 1) (a @)) b)'),
    ('update one T set a = 1 where @', '(update one T ((a 1)) @)'),
    ('delete from T where @', '(delete T @)'),
    ('delete from T where b; delete one from T where @', '(delete T b) (delete one T @)'),
    ('create table T (a int default @)', '(table T ((a int (default @))) () _)'),
    ('create table T (a int check (@))', '(table T ((a int (check _ @))) () _)'),
    ('create table T (a int, check (@))', '(table T ((a int)) ((check _ @)) _)'),
    ('alter table T add column a int default @', '(alter T (add (a int (default @))))'),
    ('alter table T add constraint c check (@)', '(alter T (rule (check c @)))'),
    ('alter table T drop check (@), add named by a', '(alter T (unrule (check @)) (named a))'),
    ('alter table T alter column a set default @', '(alter T (default a @))'),
]


class Keyword(str):
    """A token whose case doesn't matter."""


def k(words):
    return [Keyword(w) for w in words.split()]


class Maker:
    """Makes queries from the rules, along with the tree each one means. It never reads a query."""

    def __init__(self, seed, wider=False):
        self.r = Random(seed)
        # Whether to use what Hemolith added after the trial, which grammar.py can't read.
        self.wider = wider

    def name(self):
        return self.r.choice(NAMES)

    def path(self):
        return '.'.join(self.name() for _ in range(self.r.choice([1, 1, 1, 2, 2, 3])))

    @staticmethod
    def dotted(path):
        return re.findall(r'\w+|\.', path)

    def spell(self, tokens):
        """Joins tokens with odd spacing, comments and case, which only change what a column is called."""
        return self.place(tokens)[0]

    def place(self, tokens):
        """The same, with where each token starts and ends."""
        plain = self.r.random() < .3
        out, spans = '', []
        for t in tokens:
            if isinstance(t, Keyword) and not plain:
                t = self.r.choice([t, t, t.upper(), t.title()])
            wordy = out and re.match(r'[\w$]', t) and re.search(r'\w$', out)
            clash = out and (out[-1] + t[0] in ('--', "''"))
            if plain:
                gap = ' ' if out and t not in ').,;' and out[-1] not in '(.' else ''
                if (wordy or clash) and not gap:
                    gap = ' '
            else:
                gap = self.r.choice(['', '', ' ', ' ', '  ', '\n', '\t', " -- it's (a; note\n", '\r\n'])
                if (wordy or clash) and not gap:
                    gap = ' '
            out += gap + t
            spans.append((len(out) - len(t), len(out)))
        return out, spans

    def slot(self, least, depth):
        """An expression for a place that needs one holding at least this tightly."""
        tokens, node, level = self.expr(depth)
        while level < least or self.r.random() < .12:
            tokens, level = ['(', *tokens, ')'], WHOLE
        return tokens, node

    def expr(self, depth):
        """Tokens, the tree as (kind, text, parts) and how tightly it holds."""
        r = self.r
        kind = r.choice('leaf leaf leaf math math compare compare null not and or minus call call'.split()) if depth > 0 else 'leaf'
        if kind == 'leaf':
            return self.leaf()
        if kind in ('and', 'or'):
            least = NOT if kind == 'and' else AND
            tokens, first = self.slot(least, depth - 1)
            # A run in brackets joins this one.
            parts = list(first[2]) if first[0] == kind else [first[1]]
            for _ in range(r.choice([1, 1, 2, 3])):
                more, node = self.slot(least, depth - 1)
                tokens += [Keyword(kind), *more]
                parts += node[2] if node[0] == kind else [node[1]]
            return tokens, (kind, f'({kind} {" ".join(parts)})', parts), AND if kind == 'and' else OR
        if kind == 'not':
            tokens, node = self.slot(NOT, depth - 1)
            return [*k('not'), *tokens], self.tree(f'(not {node[1]})'), NOT
        if kind == 'minus':
            tokens, node = self.slot(NEGATE, depth - 1)
            return ['-', *tokens], self.tree(f'(- {node[1]})'), NEGATE
        if kind == 'null':
            tokens, node = self.slot(ADD, depth - 1)
            no = r.random() < .5
            return tokens + k('is not null' if no else 'is null'), self.tree(f'({"notnull" if no else "null"} {node[1]})'), COMPARE
        if kind == 'compare':
            op = r.choice(['=', '!=', '<', '<=', '>', '>='])
            while True:
                left, a = self.slot(ADD, depth - 1)
                right, b = self.slot(ADD, depth - 1)
                if 'null' not in (a[1], b[1]):
                    return [*left, op, *right], self.tree(f'({op} {a[1]} {b[1]})'), COMPARE
        if kind == 'math':
            op = r.choice('+-*/')
            level = ADD if op in '+-' else MULTIPLY
            left, a = self.slot(level, depth - 1)
            right, b = self.slot(level + 1, depth - 1)
            return [*left, op, *right], self.tree(f'({op} {a[1]} {b[1]})'), level
        return self.call(depth)

    @staticmethod
    def tree(text):
        return ('other', text, ())

    def leaf(self):
        r = self.r
        kind = r.choice('field field field int text param word'.split())
        if kind == 'field':
            path = self.path()
            return self.dotted(path), self.tree(path), WHOLE
        if kind == 'int':
            n = str(r.choice([0, 1, 2, 7, 10, 500, 2 ** 63 - 1]))
            return [n], self.tree(n), WHOLE
        if kind == 'text':
            raw, tree = r.choice([("'A'", "'A'"), ("''", "''"), ("'it''s'", r"'it\'s'"), ("'-- (no'", "'-- (no'"), ("'\\'", r"'\\'"),
                                  ("'é ☃'", "'é ☃'"), ("''''", r"'\''"), ("'a\nb'", r"'a\nb'")])
            return [raw], self.tree(tree), WHOLE
        if kind == 'param':
            p = '$' + self.name()
            return [p], self.tree(p), WHOLE
        word = r.choice(['null', 'true', 'false'])
        return k(word), self.tree(word), WHOLE

    def call(self, depth, fn=None):
        r = self.r
        fn = fn or r.choice(['exists', 'one', 'list', 'star', 'rows', 'total', 'total', 'total'])
        if fn in ('exists', 'one'):
            tokens, tree = self.rows(depth, sort=False)
            out = [*k(fn), '(', *tokens, ')']
            tree = f'({fn} {tree})'
            if fn == 'one' and r.random() < .5:
                if r.random() < .3:
                    out = ['(', *out, ')']
                path = self.path()
                return [*out, '.', *self.dotted(path)], self.tree(f'(get {tree} {path})'), WHOLE
            return out, self.tree(tree), WHOLE
        if fn == 'list':
            many = [self.slot(OR, depth - 1) for _ in range(r.choice([1, 1, 2, 3]))]
            how = r.choice(['', '', 'distinct'])
            tokens, tree = self.rows(depth)
            inside = commas(t for t, _ in many)
            return ([*k('list'), '(', *k(how), *inside, *k('from'), *tokens, ')'],
                    self.tree(f'(list {how + " " if how else ""}({" ".join(n[1] for _, n in many)}) {tree})'), WHOLE)
        if fn == 'star':
            if r.random() < .5:
                return [*k('count'), '(', '*', ')'], self.tree('(count *)'), WHOLE
            tokens, tree = self.rows(depth)
            return [*k('count'), '(', '*', *k('from'), *tokens, ')'], self.tree(f'(count * {tree})'), WHOLE
        if fn == 'rows':
            how = r.choice(['', '', 'distinct'])
            if self.wider and r.random() < .5:
                tokens, tree = self.rows(depth, alias=True)
            else:
                tokens, tree = self.rows(depth, alias=False, where=True)
            return [*k('count'), '(', *k(how), *tokens, ')'], self.tree(f'(count {how + " " if how else ""}* {tree})'), WHOLE
        fn = r.choice(FUNCTIONS)
        how = r.choice(['', '', 'all', 'distinct'] if fn not in ('sum', 'avg') else ['', '', 'all'])
        tokens, node = self.slot(OR, depth - 1)
        out = [*k(fn), '(', *k(how), *tokens]
        tree = f'({fn} {how + " " if how else ""}{node[1]}'
        if r.random() < .5:
            more, rows = self.rows(depth)
            out += [*k('from'), *more]
            tree += ' ' + rows
        return [*out, ')'], self.tree(tree + ')'), WHOLE

    def rows(self, depth, sort=True, alias=None, where=None):
        r = self.r
        path = self.path()
        out = self.dotted(path)
        name, cond = '_', '_'
        if alias or (alias is None and r.random() < .3):
            name = self.name()
            out += [*k('as'), name]
        if where or r.random() < .5:
            tokens, node = self.slot(OR, depth - 1)
            out += [*k('where'), *tokens]
            cond = node[1]
        tail, tree = self.tail(depth) if sort else ([], '')
        return out + tail, f'(from {path} {name} {cond}{tree})'

    def tail(self, depth):
        r = self.r
        out, keys = [], []
        if r.random() < .35:
            out += k('order by')
            many = []
            for _ in range(r.choice([1, 1, 2])):
                tokens, node = self.slot(OR, depth - 1)
                way = r.choice(['', 'asc', 'desc'])
                many.append(tokens + k(way))
                keys.append(f'({node[1]} {way or "asc"})')
            out += commas(many)
        whole = []
        for word in ('limit', 'offset'):
            if r.random() < .25:
                n = r.choice(['0', '3', '$n'])
                out += [*k(word), n]
                whole.append(n)
            else:
                whole.append('_')
        if not keys and whole == ['_', '_']:
            return out, ''
        return out, f' ({" ".join(keys)}) {whole[0]} {whole[1]}'

    def select(self, depth):
        r = self.r
        many, trees, seen = [], [], set()
        for i in range(r.choice([1, 1, 2, 3])):
            tokens, node = self.slot(OR, depth)
            is_field = re.fullmatch(r'[A-Za-z_][\w.]*', node[1]) and node[1] not in ('null', 'true', 'false')
            head = node[1].split('.')[-1] if is_field else '_'
            # one(...).name is headed name too, though the tree doesn't say so. Two columns with the same
            # tree might also be spelled the same.
            real = re.split(r'[ .]', node[1][:-1])[-1] if node[1].startswith('(get ') else node[1] if head == '_' else head
            if r.random() < .3 or real in seen:
                real = head = f'h{i}'
                tokens = [*tokens, *k('as'), head]
            seen.add(real)
            # A dotted field and its last name share a heading, so the text can differ.
            many.append(tokens)
            trees.append(f'({node[1]} {head})')
        out = k('select')
        distinct = r.random() < .2
        out += k('distinct') if distinct else []
        out += [*commas(many), *k('from')]
        table = self.name()
        source = r.choice(['table'] * 4 + ['reachable', 'shortest', 'paths', 'cheapest'])
        if source == 'table':
            out.append(table)
            place = table
        else:
            more = {'paths': r.choice(['1', '2', '$n']), 'cheapest': self.name()}.get(source)
            out += [*k(source), '(', table, *([',', more] if more else []), ')']
            place = f'({source} {table}{" " + more if more else ""})'
        alias, where, having, group = '_', '_', '_', []
        if r.random() < .3:
            alias = self.name()
            out += [*k('as'), alias]
        if r.random() < .6:
            tokens, node = self.slot(OR, depth)
            out += [*k('where'), *tokens]
            where = node[1]
        if r.random() < .25:
            many = [self.slot(OR, depth - 1) for _ in range(r.choice([1, 1, 2]))]
            out += [*k('group by'), *commas(t for t, _ in many)]
            group = [n[1] for _, n in many]
        if r.random() < .15:
            tokens, node = self.slot(OR, depth - 1)
            out += [*k('having'), *tokens]
            having = node[1]
        tail, tree = self.tail(depth)
        return out + tail, (f'(select{" distinct" if distinct else ""} ({" ".join(trees)}) {place} {alias} {where} '
                            f'({" ".join(group)}) {having}{tree})')

    def write(self, depth):
        r = self.r
        action = r.choice(['insert', 'update', 'delete'])
        one = action != 'insert' and r.random() < .4
        # grammar.py always takes `one` as the keyword here, so leave out the names that need care.
        table = r.choice([n for n in NAMES if n not in ('one', 'set')])
        out = {'insert': k('insert into'), 'update': k('update'), 'delete': k('delete')}[action]
        out = out + (k('one') if one else []) + (k('from') if action == 'delete' else []) + [table]
        tree = f'({action}{" one" if one else ""} {table}'
        if action != 'delete':
            sets, trees = [], []
            for field in r.sample(NAMES, r.choice([1, 2, 3])):
                tokens, node = self.slot(OR, depth)
                sets.append([field, '=', *tokens])
                trees.append(f'({field} {node[1]})')
            out += [*k('set'), *commas(sets)]
            tree += f' ({" ".join(trees)})'
        if action != 'insert':
            tokens, node = self.slot(OR, depth)
            out += [*k('where'), *tokens]
            tree += ' ' + node[1]
        return out, tree + ')'

    def field(self, name):
        r = self.r
        opts, optional = [], r.random() < .4
        if r.random() < .3:
            tables = r.sample(MORE_NAMES, r.choice([1, 1, 2, 3]))
            out = [name, *k('references'), *commas(([t] for t in tables), '|')]
            inverse = r.choice(['_', '_', r.choice(MORE_NAMES)])
            rule = r.choice(['', 'restrict', 'cascade'] + ['set null'] * optional)
            if inverse != '_':
                opts.append([*k('inverse'), inverse])
            if rule:
                opts.append(k('on delete ' + rule))
            tree = f'(ref ({" ".join(tables)}) {inverse} {rule.replace("set ", "") or "restrict"})'
        else:
            tokens, tree = self.type()
            out = [name, *tokens]
        if optional:
            opts.append(k('optional'))
            tree += ' optional'
        if r.random() < .2:
            tokens, constraint = self.constraint()
            opts.append([*tokens, *k('unique')])
            tree += f' (unique {constraint})'
        if r.random() < .3:
            tokens, node = self.slot(OR, r.choice([0, 0, 1, 2]))
            opts.append([*k('default'), *tokens])
            tree += f' (default {node[1]})'
        if r.random() < .2:
            tokens, node = self.check()
            opts.append(tokens)
            tree += ' ' + node
        r.shuffle(opts)
        return [*out, *(t for o in opts for t in o)], f'({name} {tree})'

    def type(self):
        r = self.r
        kind = r.choice('text boolean bytes json int float date time timestamp decimal decimal enum enum named named named'.split())
        if kind == 'decimal':
            places = r.choice([0, 2, 9, 28])
            return [*k(kind), '(', str(places), ')'], f'(decimal {places})'
        if kind == 'enum':
            return self.enum()
        if kind == 'named':
            name = r.choice(TYPE_NAMES)
            return [name], f'(type {name})'
        return k(kind), kind

    def enum(self):
        many = self.r.sample(TEXTS, self.r.choice([1, 2, 3]))
        return [*k('enum'), '(', *commas([x] for x, _ in many), ')'], f'(enum {" ".join(t for _, t in many)})'

    def value_change(self):
        (a, a_tree), (b, b_tree) = self.r.sample(TEXTS, 2)
        verb = self.r.choice(['add', 'rename', 'drop'])
        if verb == 'rename':
            return [*k('rename value'), a, *k('to'), b], f'(renamevalue {a_tree} {b_tree})'
        return [*k(verb + ' value'), a], f'({verb}value {a_tree})'

    def indexed(self):
        """Some fields of an index. asc is the same as leaving it out."""
        out, trees = [], []
        for name in self.r.sample(MORE_NAMES, self.r.choice([1, 1, 2, 3])):
            way = self.r.choice(['', 'asc', 'desc'])
            out.append([name, *k(way)])
            trees.append(f'(desc {name})' if way == 'desc' else name)
        return ['(', *commas(out), ')'], f'({" ".join(trees)})'

    def constraint(self):
        name = self.r.choice(['_', self.r.choice(MORE_NAMES)])
        return ([] if name == '_' else [*k('constraint'), name]), name

    def check(self):
        start, name = self.constraint()
        tokens, node = self.slot(OR, self.r.choice([1, 2]))
        return [*start, *k('check'), '(', *tokens, ')'], f'(check {name} {node[1]})'

    def rule(self, fields):
        if self.r.random() < .4:
            return self.check()
        start, name = self.constraint()
        some = self.r.sample(fields, self.r.choice([1, min(2, len(fields))]))
        return [*start, *k('unique'), '(', *commas([f] for f in some), ')'], f'(unique {name} ({" ".join(some)}))'

    def ends(self, fields, named=True):
        r = self.r
        a, b = r.sample(fields, 2)
        if self.r.random() < .5:
            return [*k('from'), a, *k('to'), b], f'(from {a} {b})'
        own = r.choice(MORE_NAMES) if named and r.random() < .5 else ''
        return [*k('between'), a, *k('and'), b, *(k('inverse') + [own] if own else [])], f'(between {a} {b}{" " + own if own else ""})'

    def change(self):
        r = self.r
        a, b = r.sample(MORE_NAMES, 2)
        column = [*k('alter column'), a]
        how = r.randrange(25)
        if how in (0, 1):
            tokens, tree = self.field(a)
            return [*k('add column'), *tokens], f'(add {tree})'
        if how == 2:
            data = r.random() < .5
            return [*k('drop column'), a, *k('with data' if data else '')], f'(drop {a} {"data" if data else "_"})'
        if how == 3:
            return [*k('rename to'), a], f'(rename {a})'
        if how == 4:
            return [*k('rename column'), a, *k('to'), b], f'(rename {a} {b})'
        if how == 5:
            tokens, tree = self.type()
            return [*column, *k('type'), *tokens], f'(type {a} {tree})'
        if how == 6:
            tables = r.sample(MORE_NAMES, r.choice([1, 2]))
            return [*column, *k('type references'), *commas(([t] for t in tables), '|')], f'(type {a} (ref ({" ".join(tables)})))'
        if how == 7:
            tokens, node = self.slot(OR, r.choice([0, 1, 2]))
            return [*column, *k('set default'), *tokens], f'(default {a} {node[1]})'
        if how == 8:
            what = r.choice(['default', 'inverse'])
            return [*column, *k('drop ' + what)], f'({what} {a})'
        if how == 9:
            verb, tree = r.choice([('set', 'optional'), ('drop', 'required')])
            return [*column, *k(verb + ' optional')], f'({tree} {a})'
        if how == 10:
            rule = r.choice(['restrict', 'cascade', 'set null'])
            return [*column, *k('set on delete ' + rule)], f'(delete {a} {rule.replace("set ", "")})'
        if how == 11:
            return [*column, *k('set inverse'), b], f'(inverse {a} {b})'
        if how in (12, 13):
            tokens, tree = self.rule(MORE_NAMES)
            return [*k('add'), *tokens], f'(rule {tree})'
        if how == 14:
            return [*k('drop constraint'), a], f'(unrule {a})'
        if how in (15, 16):
            tokens, tree = self.ends(MORE_NAMES, named=how == 15)
            return [*k('add' if how == 15 else 'drop'), *tokens], f'({"ends" if how == 15 else "unends"} {tree})'
        if how in (17, 18):
            tokens, tree = self.value_change()
            return [*column, *tokens], f'(value {a} {tree})'
        if how == 19:
            some = r.sample(MORE_NAMES, r.choice([1, 2, 3]))
            return [*k('drop unique'), '(', *commas([f] for f in some), ')'], f'(unrule (unique ({" ".join(some)})))'
        if how == 20:
            tokens, node = self.slot(OR, r.choice([1, 2]))
            return [*k('drop check'), '(', *tokens, ')'], f'(unrule (check {node[1]}))'
        if how == 23:
            return [*k('set inverse'), a], f'(pair_inverse {a})'
        if how == 24:
            return k('drop inverse'), '(pair_inverse)'
        return [*k('add named by' if how == 21 else 'drop named by'), a], f'({"named" if how == 21 else "unnamed"} {a})'

    def structure(self):
        r = self.r
        kind = r.choice('create create create create alter alter alter alter index index type type drop drop drop'.split())
        table = r.choice(MORE_NAMES)
        if kind == 'create':
            names = r.sample(MORE_NAMES, r.choice([1, 2, 3, 5]))
            fields = [self.field(n) for n in names]
            rules = [self.rule(names) for _ in range(r.choice([0, 0, 1, 2]))]
            ends = [self.ends(names)] if len(names) > 1 and r.random() < .3 else []
            by = [([*k('named by'), n], f' (named {n})') for n in r.sample(names, 1) if r.random() < .3]
            # Lines can be mixed as long as fields stay in order, and rules do too.
            order = [0] * len(fields) + [1] * len(rules) + [2] * len(ends) + [3] * len(by)
            r.shuffle(order)
            left = [iter(fields), iter(rules), iter(ends), iter(by)]
            lines = [next(left[i])[0] for i in order]
            # The tree has the unique rules before the checks.
            rules.sort(key=lambda rule: rule[1].startswith('(check'))
            return ([*k('create table'), table, '(', *commas(lines), ')'],
                    f'(table {table} ({" ".join(t for _, t in fields)}) ({" ".join(t for _, t in rules)}) '
                    f'{ends[0][1] if ends else "_"}{by[0][1] if by else ""})')
        if kind == 'alter':
            many = [self.change() for _ in range(r.choice([1, 1, 2, 3]))]
            return [*k('alter table'), table, *commas(t for t, _ in many)], f'(alter {table} {" ".join(t for _, t in many)})'
        if kind == 'index':
            name, (tokens, tree) = r.choice(['_', r.choice(MORE_NAMES)]), self.indexed()
            if r.random() < .3:
                return [*k('drop index on'), table, *tokens], f'(dropindex (on {table} {tree}))'
            return [*k('create index'), *([] if name == '_' else [name]), *k('on'), table, *tokens], f'(index {name} {table} {tree})'
        if kind == 'type':
            how, name = r.choice(['create', 'create', 'value', 'value', 'rename']), r.choice(TYPE_NAMES)
            if how == 'create':
                tokens, tree = self.enum()
                return [*k('create type'), name, *k('as'), *tokens], tree.replace('(enum', f'(createtype {name}', 1)
            # Only a new name has to be one a type can have.
            if how == 'rename':
                return [*k('alter type'), table, *k('rename to'), name], f'(altertype {table} (rename {name}))'
            tokens, tree = self.value_change()
            return [*k('alter type'), table, *tokens], f'(altertype {table} {tree})'
        if r.random() < .5:
            what = r.choice(['index', 'type'])
            return [*k('drop ' + what), table], f'(drop{what} {table})'
        data = r.random() < .5
        return [*k('drop table'), table, *k('with data' if data else '')], f'(droptable {table} {"data" if data else "_"})'

    def deep(self, most, brackets):
        """An expression with `most` levels, or that many brackets, calls, nots and minus signs around
        something. Gives its text, its tree, its levels and those brackets. It's made from the inside out."""
        r = self.r
        text, tree, around = r.choice([('a', 'a', 0), ('$p', '$p', 0), ("'x'", "'x'", 0), ('count(*)', '(count *)', 1)])
        levels, holds = 1, WHOLE
        while max(levels, around) < most:
            form, shape, least, level, more = r.choice(PLACES)
            for _ in range((holds < least) + (brackets and r.random() < .4)):
                text, around = f'({text})', around + 1
            word = shape[1:].split()[0]
            if word in ('and', 'or') and tree.startswith(f'({word} '):
                # A run inside another joins it, so there's no new level.
                tree = shape.replace('@', tree[len(word) + 2:-1])
            else:
                tree, levels = shape.replace('@', tree), levels + 1
            text, holds, around = form.replace('@', text), level, around + more
        return text, tree, levels, around

    def request(self):
        many = [self.select(self.r.choice([1, 1, 2, 3])) if self.r.random() < .7 else self.write(self.r.choice([1, 2]))
                for _ in range(self.r.choice([1, 1, 1, 1, 2]))]
        tokens = commas((t for t, _ in many), ';')
        if self.r.random() < .2:
            tokens.append(';')
        return tokens, ' '.join(t for _, t in many)

    def damage(self, tokens):
        """The same tokens with a few of them lost, repeated, swapped, replaced or bracketed."""
        r, out = self.r, list(tokens)
        for _ in range(r.choice([1, 1, 1, 2, 3])):
            i = r.randrange(len(out))
            how = r.choice('lose repeat swap replace replace add bracket cut'.split())
            if how == 'lose' and len(out) > 1:
                del out[i]
            elif how == 'repeat':
                out.insert(i, out[i])
            elif how == 'swap':
                j = r.randrange(len(out))
                out[i], out[j] = out[j], out[i]
            elif how in ('replace', 'add'):
                new = r.choice([*k('not and or is null as from where order by group having limit offset distinct all select one count sum set desc true'),
                                *'( ) , . * - + = != < >= ; / <>'.split(), 'a', '5', "'t'", '$p'])
                out[i:i + (how == 'replace')] = [new]
            elif how == 'bracket':
                j = min(len(out), i + r.choice([1, 2, 3, 4, 5]))
                out[i:j] = ['(', *out[i:j], ')']
            elif i > 0:
                del out[i:]
        return out


def commas(parts, mark=','):
    out = []
    for p in parts:
        out += [mark, *p] if out else p
    return out


def escape(text):
    return text.replace('\\', '\\\\').replace('\n', '\\n').replace('\t', '\\t').replace('\r', '\\r')


def reads(seed, count, room=None, corpus=True):
    """Lines of kind, query and expected tree. Kinds are corpus, made and damaged."""
    maker = Maker(seed)
    lines = []
    for line in (HERE / 'corpus.txt').read_text().splitlines() if corpus else []:
        query = line.replace('\\\\', '\0').replace('\\n', '\n').replace('\\t', '\t').replace('\0', '\\')
        lines.append(f'corpus\t{line}\t{neutral(query) or "!"}')
    used = sum(len(x.encode()) + 1 for x in lines)
    for i in range(count):
        tokens, tree = maker.request()
        if i % 2:
            tokens = maker.damage(tokens)
            query = maker.spell(tokens)
            line = f'damaged\t{escape(query)}\t{neutral(query) or "!"}'
        else:
            query = maker.spell(tokens)
            read = neutral(query)
            if read != tree:
                raise SystemExit(f'The rules and grammar.py disagree about\n{query}\n{tree}\n{read}')
            line = f'made\t{escape(query)}\t{tree}'
        if room and len(line) > 700:
            continue
        used += len(line.encode()) + 1
        if room and used > room:
            break
        lines.append(line)
    return lines


def headings(seed, count):
    """Lines of query, tree and what each column is called, from where its first and last tokens landed.
    Some count rows that have another name, as in count(a as b where b.c)."""
    maker = Maker(seed, wider=True)
    r, lines = maker.r, []
    for _ in range(count):
        tokens, columns, places, trees = k('select'), [], [], []
        for i in range(r.choice([1, 2, 3, 4])):
            # The same column again is only a clash if it's also spelled the same.
            if columns and r.random() < .3:
                column = r.choice(columns)
            elif r.random() < .1:
                column = maker.call(r.choice([1, 2]), 'rows')[:2]
            else:
                column = maker.slot(OR, r.choice([0, 0, 1, 2]))
            columns.append(column)
            tokens += [','] if i else []
            first = len(tokens)
            tokens += column[0]
            last = len(tokens) - 1
            is_field = re.fullmatch(r'[A-Za-z_][\w.]*', column[1][1]) and column[1][1] not in ('null', 'true', 'false')
            if (is_field or column[1][1].startswith('(get ')) and tokens[last] != ')':
                first = last
            head = column[1][1].split('.')[-1] if is_field else '_'
            if r.random() < .15:
                head = maker.name()
                tokens += [*k('as'), head]
                first = last = len(tokens) - 1
            places.append((first, last))
            trees.append(f'({column[1][1]} {head})')
        query, spans = maker.place([*tokens, *k('from'), 'T'])
        names = [query[spans[first][0]:spans[last][1]] for first, last in places]
        good = [f'(select ({" ".join(trees)}) T _ _ () _)', *names]
        lines.append('\t'.join(escape(x) for x in [query, *(['!'] if len(set(names)) < len(names) else good)]))
    return lines


def structures(seed, count):
    """Lines of command and the tree it was made from."""
    maker = Maker(seed)
    lines = []
    for _ in range(count):
        many = [maker.structure() for _ in range(maker.r.choice([1, 1, 1, 2]))]
        lines.append(f'{escape(maker.spell(commas((t for t, _ in many), ";")))}\t{" ".join(t for _, t in many)}')
    return lines


def deeps(seed, count):
    """Lines of request, tree or ! if it's over a limit, and how many levels its deepest expression has."""
    maker = Maker(seed)
    lines = []
    for i in range(count):
        clause, shape = CLAUSES[i % len(CLAUSES)]
        over = (i + i // len(CLAUSES)) % 2
        text, tree, levels, around = maker.deep(MOST + over, brackets=i % 3 == 0)
        query, tree = clause.replace('@', text), shape.replace('@', tree)
        if ' table ' not in clause and neutral(query) != tree:
            raise SystemExit(f'The rules and grammar.py disagree about\n{query}\n{tree}\n{neutral(query)}')
        lines.append(f'{query}\t{tree if max(levels, around) <= MOST else "!"}\t{levels}')
    return lines


ROWS = [(1, 2, 3, 0), (0, 0, 1, None), (None, 1, None, 2), (-3, 2, -2, 1), (None, None, None, None)]


def values(seed, count):
    """Lines of expression and its value for each of ROWS, worked out by SQLite."""
    maker = Maker(seed)
    r = maker.r
    db = sqlite3.connect(':memory:')
    db.execute('create table t (id integer primary key, a, b, c, d)')
    db.executemany('insert into t (a, b, c, d) values (?, ?, ?, ?)', ROWS)

    def leaf():
        x = r.choice(['a', 'b', 'c', 'd', '0', '1', '2', '3', 'null', 'true', 'false'])
        return (k(x) if len(x) > 1 else [x]), maker.tree(x), WHOLE

    def call(depth):
        return leaf()

    maker.leaf, maker.call = leaf, call
    lines, made = [], 0
    while made < count:
        tokens, _ = maker.slot(OR, r.choice([1, 2, 2, 3, 4]))
        if len(tokens) < 3:
            continue
        text = maker.spell(tokens)
        found = [x for x, in db.execute(f'select {text} from t order by id')]
        if any(isinstance(x, float) for x in found):
            continue
        lines.append(f'{escape(text)}\t{",".join("null" if x is None else str(x) for x in found)}')
        made += 1
    return lines


IS_NULL, IS_NOT_NULL = '{is null}', '{is not null}'


class Foreign(Maker):
    """Makes expressions that have one thing in them that SQLite reads and Hemolith doesn't."""
    used = True

    def leaf(self):
        x = self.r.choice(['a', 'b', 'c', 'd', '0', '1', '2', 'null', 'true', 'false'])
        return (k(x) if len(x) > 1 else [x]), self.tree(x), WHOLE

    def call(self, depth):
        return self.leaf()

    def expr(self, depth):
        r = self.r
        if self.used or depth == 0 or r.random() < .4:
            return super().expr(depth)
        self.used = True
        (x, _), (y, _), (z, _) = (self.slot(ADD, depth - 1) for _ in range(3))
        sign = r.choice(['=', '!=', '<', '<=', '>', '>='])
        maybe_not = k(r.choice(['is', 'is not']))
        kind = r.choice(['sign', 'truth', 'null', 'equals null', 'answer'])
        if kind == 'sign':
            out = [*x, r.choice(['==', '<>']), *y]
        elif kind == 'truth':
            # SQLite takes any number but 0 as true, so only ask about something that's true or false.
            whole = [*x, sign, *y]
            out = [*(['(', *whole, ')'] if r.random() < .8 else whole), *maybe_not, *k(r.choice(['true', 'false']))]
        elif kind == 'equals null':
            out = [*x, r.choice([IS_NULL, IS_NOT_NULL])]
        elif kind == 'null':
            out = [*x, sign, *y, *maybe_not, *k('null')]
        else:
            out = [*x, r.choice(['<', '<=', '>', '>=']), *y, r.choice(['=', '!=']), *z]
        return out, self.tree('?'), COMPARE


def mended(seed, count):
    """Lines of where it goes, an expression, and SQLite's answer for each of ROWS. That's its value in a
    select, and whether it finds the row in a where."""
    maker = Foreign(seed)
    r = maker.r
    db = sqlite3.connect(':memory:')
    db.execute('create table t (id integer primary key, a, b, c, d)')
    db.executemany('insert into t (a, b, c, d) values (?, ?, ?, ?)', ROWS)
    # Hemolith corrects `limit 1, 2` to `limit 2 offset 1`.
    if [*db.execute('select id from t order by id limit 1, 2')] != [*db.execute('select id from t order by id limit 2 offset 1')]:
        raise SystemExit('limit 1, 2 means something else')
    lines = []
    while len(lines) < count:
        maker.used = False
        tokens, tree = maker.slot(OR, r.choice([1, 2, 2, 3]))
        # A comparison throws away a side that's only null, and the foreign part can go with it.
        if '?' not in tree[1]:
            continue
        text = maker.spell(tokens)
        # In SQLite `= null` is never true, so ask it what the writer must have meant.
        found = [x for x, in db.execute(f'select {text.replace(IS_NULL, " is null ").replace(IS_NOT_NULL, " is not null ")} from t order by id')]
        text = text.replace(IS_NULL, '= null ').replace(IS_NOT_NULL, '!= null ')
        if any(isinstance(x, float) for x in found):
            continue
        place = r.choice(['select', 'where'])
        if place == 'where':
            found = [int(bool(x)) for x in found]
        lines.append(f'{place}\t{escape(text)}\t{",".join("null" if x is None else str(x) for x in found)}')
    return lines


def literals(seed, count):
    r = Random(seed)
    lines = []
    for i in range(count):
        kind = ('float', 'date', 'time', 'timestamp', 'timestamp', 'json', 'bytes', 'uuid', 'int', 'decimal')[i % 10]
        body, want = globals()['one_' + kind](r)
        if '\0' not in body:
            lines.append(f'{kind}\t{escape(body)}\t{want}')
    return lines


def digits(r, n):
    return ''.join(r.choice('0123456789') for _ in range(n))


def one_float(r):
    whole = r.choice(['0', '1', '9', str(r.randrange(1, 10 ** r.choice([3, 9, 18, 25])))])
    body = whole + r.choice(['', '.' + digits(r, r.choice([1, 3, 17, 30]))]) + r.choice('eE') + r.choice(['', '+', '-']) + str(r.choice([0, 1, 5, 22, 23, 300, 307, 308, 309, 320, 324, 400]))
    x = float(body)
    zero = not re.search('[1-9]', re.split('[eE]', body)[0])
    if x == float('inf') or (x == 0 and not zero):
        return body, '!'
    return body, struct.pack('>d', x).hex()


def one_int(r):
    n = r.choice([0, 7, 2 ** 63 - 1, 2 ** 63, 2 ** 63 + 1, 2 ** 64, 10 ** 19, r.randrange(10 ** 18), r.randrange(10 ** 20)]) * r.choice([1, -1])
    return str(n), str(n) if -2 ** 63 <= n < 2 ** 63 else '!'


def one_decimal(r):
    body = r.choice(['', '-']) + r.choice(['0', str(r.randrange(1, 10 ** r.choice([1, 5, 14, 26, 28])))]) + '.' + r.choice(['0', '00', digits(r, r.choice([1, 2, 5, 14, 27, 28, 29]))])
    significant = body.replace('-', '').replace('.', '').lstrip('0')
    if len(significant) > 28 or len(body.split('.')[1]) > 28:
        return body, '!'
    return body, body.lstrip('-') if not significant else body


def spoil(r, body):
    """Usually leaves the text alone. Sometimes changes, adds or drops a character."""
    if r.random() < .7:
        return body
    i = r.randrange(len(body))
    return r.choice([body[:i] + body[i + 1:], body[:i] + r.choice('0129:-+.TZ xé') + body[i + 1:], body + r.choice(' 0Z'), body[:i] + ' ' + body[i:]])


def day_text(r):
    y = r.choice([0, 1, 4, 99, 100, 400, 1582, 1600, 1899, 1900, 1969, 1970, 1999, 2000, 2024, 2026, 2100, 9998, 9999])
    return f'{y:04}-{r.choice([0, 1, 2, 2, 2, 3, 4, 6, 9, 11, 12, 12, 13]):02}-{r.choice([0, 1, 1, 15, 28, 29, 30, 31, 31, 32]):02}'


def clock_text(r):
    fraction = r.choice(['', '', '.' + digits(r, r.choice([0, 1, 3, 6, 6, 7]))])
    return f'{r.choice([0, 0, 9, 12, 23, 23, 24]):02}:{r.choice([0, 30, 59, 59, 60]):02}:{r.choice([0, 7, 59, 59, 60]):02}{fraction}'


def day_of(body):
    m = re.fullmatch(r'(\d{4})-(\d\d)-(\d\d)', body, re.A)
    try:
        return date(*map(int, m.groups())).toordinal() - date(1970, 1, 1).toordinal() if m else None
    except ValueError:
        return None


def micros_of(body):
    m = re.fullmatch(r'(\d\d):(\d\d):(\d\d)(?:\.(\d{1,6}))?', body, re.A)
    if not m or int(m[1]) > 23 or int(m[2]) > 59 or int(m[3]) > 59:
        return None
    return ((int(m[1]) * 60 + int(m[2])) * 60 + int(m[3])) * 10 ** 6 + int((m[4] or '').ljust(6, '0'))


def one_date(r):
    body = spoil(r, day_text(r))
    day = day_of(body)
    return body, '!' if day is None else day


def one_time(r):
    body = spoil(r, clock_text(r))
    at = micros_of(body)
    return body, '!' if at is None else at


def one_timestamp(r):
    zone = r.choice(['Z', 'Z', '+11:00', '-05:00', '+05:30', '-00:30', '+15:59', '-15:59', '+16:00', '+00:00', '', '+11', '+1100', '+10:60', 'z'])
    body = spoil(r, r.choice([day_text(r), '2026-12-31', '0001-01-01', '9999-12-31']) + r.choice('TT ') + r.choice([clock_text(r), '09:30:00', '00:00:00', '23:59:59.999999']) + zone)
    m = re.fullmatch(r'(.{10})[T ](.*?)(?:Z|([+-])(\d\d):(\d\d))', body, re.A)
    if not m:
        return body, '!'
    day, at = day_of(m[1]), micros_of(m[2])
    if day is None or at is None:
        return body, '!'
    ahead = 0
    if m[3]:
        ahead = int(m[4]) * 60 + int(m[5])
        # Hemolith stops at 15:59, as Postgres does.
        if int(m[5]) > 59 or ahead > 959:
            return body, '!'
        ahead *= 1 if m[3] == '+' else -1
    moment = day * 86400 * 10 ** 6 + at - ahead * 60 * 10 ** 6
    first, last = (date(1, 1, 1).toordinal() - date(1970, 1, 1).toordinal()) * 86400 * 10 ** 6, (date(9999, 12, 31).toordinal() + 1 - date(1970, 1, 1).toordinal()) * 86400 * 10 ** 6
    return body, moment if first <= moment < last else '!'


def one_json(r):
    def value(depth):
        kind = r.choice('int float text word list object'.split()) if depth else r.choice('int text word'.split())
        if kind == 'int':
            return r.choice([0, -1, 12, 10 ** 20])
        if kind == 'float':
            return r.choice([1.5, -2e30, 1e-9])
        if kind == 'text':
            return r.choice(['', 'a', 'é"\\', "it's", '\n\t', '☃'])
        if kind == 'word':
            return r.choice([None, True, False])
        if kind == 'list':
            return [value(depth - 1) for _ in range(r.randrange(4))]
        return {r.choice('abcd'): value(depth - 1) for _ in range(r.randrange(4))}
    body = json.dumps(value(r.randrange(4)), ensure_ascii=r.random() < .5, indent=r.choice([None, 1]))
    if r.random() < .5 and body:
        i = r.randrange(len(body))
        body = r.choice([body[:i] + body[i + 1:], body[:i] + r.choice('{}[],:"\\0-.e x\t') + body[i:], body[:i], body + r.choice(['', ' ', ']', '1'])])

    def refuse(_):
        raise ValueError
    try:
        json.loads(body, parse_constant=refuse)
        return body, 'ok'
    except (ValueError, RecursionError):
        return body, '!'


def one_bytes(r):
    body = r.choice(['', '', '', '\\x', 'x', '0x']) + ''.join(r.choice('0123456789abcdefABCDEF') for _ in range(r.randrange(9)))
    body = spoil(r, body) if body else body
    good = re.fullmatch(r'((?:[0-9a-fA-F]{2})*)', body)
    return body, 'x' + good[1].lower() if good else '!'


def one_uuid(r):
    h = ''.join(r.choice('0123456789abcdefABCDEF') for _ in range(32))
    body = spoil(r, r.choice([f'{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}'] * 4 + [h, '{' + h + '}']))
    good = re.fullmatch(r'[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', body)
    return body, body.replace('-', '').lower() if good else '!'


def save(folder, seed, count, room=None):
    """Writes the files. Without a limit on room, the work is split between processes."""
    if room:
        parts = {'reads.txt': reads(seed, count, room), 'structure.txt': structures(seed, count // 5),
                 'headings.txt': headings(seed, count // 5), 'deep.txt': deeps(seed, 2 * len(CLAUSES)),
                 'values.txt': values(seed, count // 2), 'mended.txt': mended(seed, count // 2), 'literals.txt': literals(seed, count)}
    else:
        pieces = 8
        each = count // pieces
        with ProcessPoolExecutor(pieces) as pool:
            many = {
                'reads.txt': [pool.submit(reads, f'{seed}/{i}', each, corpus=i == 0) for i in range(pieces)],
                'structure.txt': [pool.submit(structures, f'{seed}/{i}', each) for i in range(pieces)],
                'headings.txt': [pool.submit(headings, f'{seed}/{i}', each) for i in range(pieces)],
                'deep.txt': [pool.submit(deeps, f'{seed}/{i}', each // 20) for i in range(pieces)],
                'values.txt': [pool.submit(values, f'{seed}/{i}', each // 2) for i in range(pieces)],
                'mended.txt': [pool.submit(mended, f'{seed}/{i}', each) for i in range(pieces)],
                'literals.txt': [pool.submit(literals, f'{seed}/{i}', each) for i in range(pieces)],
            }
            parts = {name: [line for job in jobs for line in job.result()] for name, jobs in many.items()}
    for name, lines in parts.items():
        (folder / name).write_text('\n'.join(lines) + '\n')
        print(f'{name}: {len(lines)} cases')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('what', choices=['write', 'run'])
    p.add_argument('--count', type=int, default=20000)
    p.add_argument('--seed', type=int, default=7)
    a = p.parse_args()
    if a.what == 'write':
        save(HERE, 1, 4000, 280_000)
        return
    with tempfile.TemporaryDirectory(prefix='hemolith-query-') as folder:
        save(Path(folder), a.seed, a.count)
        env = dict(os.environ, HEMOLITH_QUERY_CASES=folder, BLOOD_NO_VERDICT_CACHE='1')
        done = subprocess.run(['blood', 'test', 'hemolith/query', '-k', 'compare:', '--show-output'], cwd=ROOT, env=env)
        raise SystemExit(done.returncode)


if __name__ == '__main__':
    main()
