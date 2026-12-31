"""Does the changes changes.py makes in Postgres, with real `alter table` commands, and compares every row.

Postgres does some things differently on purpose, and README.md lists them. Where it can still say which rows are in the way, it's
asked for them first. An enum here is text with a check, and a reference to several tables is two columns.
"""
import contextlib
import re
from collections import Counter
from dataclasses import replace

from . import generate
from .changes_case import STATIC, Case, Outcome, ask, by_rows, opened, said, used
from .databases import SqlError, columns_of, decode, quoted
from .reference import structure_text as s
from .reference import text as t
from .shape import Shape, atoms, bare, is_change, write
from .to_sql import Disagree, Scope, Skip, Sql, Translator, translate

MOST_DECIMAL = 2**96 - 1
WORDS = "Hemolith refuses it for its words, and Postgres has other rules for those"
NOTHING_THERE = "Postgres has nothing like it, and it changes no rows"
SEVERAL_TABLES = "Postgres has no reference to several tables, so nothing there follows its delete rule"
COPIED = "a reference to several tables was in reach, so the delete was copied, and Postgres followed no delete rule"
ALIKE = "two names only differ in their capitals, and Postgres gets every name in small letters"
# How Postgres words each reason to refuse a row, by our code for it. Any other error means that changes_sql.py sent something wrong.
SAYS = {"unique_clash": ("duplicate key value violates unique constraint", "could not create unique index"),
        "check_failed": ('violates check constraint "rule ',), "needs_value": ("violates not-null constraint",),
        "missing_row": ("insert or update on table",), "delete_blocked": ("update or delete on table",),
        "bad_value": ('violates check constraint "choices of ', "invalid input syntax for type", "out of range", "numeric field overflow")}
# What Postgres can't be asked about, because it keeps no names for them.
ABSENT = {"set inverse", "drop inverse", "add named by", "drop named by"}
# The kinds of change it never has anything for, as `KINDS` calls them. `add between` isn't one, because it does change a unique rule on the pair.
NEVER_THERE = {*ABSENT, "set inverse of a pair", "drop inverse of a pair", "add from", "drop from", "create type", "drop type", "alter type rename to"}


class Refusal(Exception):
    """Postgres says the rows don't suit a change. `codes` are the ones of ours that say the same."""
    def __init__(self, *codes, misfits=None):
        super().__init__(" or ".join(codes))
        self.codes, self.misfits = codes, misfits


def refusal(error):
    """What Postgres refused a row for. If it isn't about a row, the error goes on as it is, and nobody takes it for an answer."""
    codes = [code for code, said in SAYS.items() if any(part in str(error) for part in said)]
    return Refusal(*codes) if codes else error


def alike(shape):
    """Whether Postgres couldn't tell two of the names apart."""
    return any(len(set(map(quoted, names))) < len(names) for names in (shape.tables, *(["id", *table.fields] for table in shape.tables.values())))


class Waits(Exception):
    """A unique rule has to wait for the end of the request, and Postgres can't change the table until it's looked at it."""


class Side:
    """One Postgres database that goes through the same requests."""

    def __init__(self, checks):
        self.checks, self.engine, self.number = checks, checks.engine, 0
        self.reads, self.waiting = Counter(), None
        self.absent, self.delete_rules = {}, []     # for one request: changes nobody could be asked about, and the ones that set a delete rule
        self.copied = 0         # how many deletes of this request were copied
        self.late = False       # whether this request keeps its unique rules out of Postgres until it ends

    def send(self, sql):
        return self.engine.send(sql)

    def do(self, sql):
        """Sends something that has no answer, or keeps it until `together` ends."""
        if self.waiting is None:
            self.send(sql)
        else:
            self.waiting.append(sql)

    @contextlib.contextmanager
    def together(self):
        """Sends everything in one go, because each trip to Postgres takes longer than the work does. If one part fails, they all do."""
        self.waiting = []
        try:
            yield
            found = self.waiting
        finally:
            self.waiting = None
        if found:
            self.send(" \\;\n".join(found))

    def column(self, sql):
        return [row[0] for row in self.send(sql)]

    # A case

    def compare(self, case, asked):
        shape, rows, outcomes = Shape.of(case.tables), case.rows, []
        if alike(shape):
            return [Outcome(ALIKE)] * len(asked)
        self.open(shape, rows)
        for i, (request, one) in enumerate(zip(case.requests, asked), 1):
            try:
                outcomes.append(self.either_way(shape, rows, request, one, case.params))
            except Skip as why:
                outcomes.append(Outcome(str(why)))
            except generate.Different as error:
                self.leave()
                raise generate.Different(f"Request {i}: {error}", generate.kind_of(error)) from None
            except SqlError as error:
                self.leave()
                raise generate.Different(f"Request {i}: Postgres refuses something it should take, so changes_sql.py needs a look: {error}") from None
            if one.code is None:
                for tree in filter(is_change, request):
                    shape = shape.after(tree)
            rows = one.dump
            if alike(shape):
                return outcomes + [Outcome(ALIKE)] * (len(asked) - i)
            if outcomes[-1].skipped and one.code is None:
                self.open(shape, rows)
        return outcomes

    def leave(self):
        self.send("rollback")

    def open(self, shape, rows):
        """Starts again with these tables and rows."""
        self.leave()
        with self.together():
            self.do("set client_min_messages to error")
            if self.number:
                self.do(f"drop schema c{self.number} cascade")
            self.number += 1
            self.do(f"create schema c{self.number}")
            self.do(f"set search_path to c{self.number}")
            for table in shape.tables.values():
                self.create(shape, table)
                for row in rows.get(table.name, ()):
                    self.insert(table, row, table.fields)
            for table in shape.tables.values():
                self.add_rules(shape, table)

    # A request

    def either_way(self, *args):
        """Runs a request. Postgres can't change a table while a unique rule on it waits for the end, and Hemolith can. So if
        that's in the way, it runs again without those rules. It's asked for clashes when Hemolith should look, and gets the rules
        at the end."""
        try:
            return self.request(*args)
        except Waits:
            self.late = True
        try:
            return self.request(*args)
        finally:
            self.late = False

    def request(self, shape, rows, request, one, params):
        if one.code in STATIC:
            return Outcome(WORDS)
        if one.code in ("inexact", "number_overflow", "underflow", "divide_by_zero"):
            return Outcome("Hemolith refuses arithmetic that Postgres rounds, or gives another error for")
        if one.code == "does_not_fit" and one.misfits is None:
            return Outcome("a default doesn't fit, and Postgres would round it")
        self.db, self.absent, self.delete_rules, self.copied, place = opened(shape, rows), {}, [], 0, 0
        self.send("begin")
        self.send("set constraints all deferred")
        if self.late:
            for table in shape.tables.values():
                self.drop_rules(table)
                self.add_rules(shape, table)
        try:
            for i, part in enumerate(self.parts(request)):
                if is_change(part[0]):
                    self.list(shape, atoms(part), place)
                    place += len(atoms(part))
                    for tree in part:
                        shape = shape.after(tree)
                else:
                    self.row_statement(shape, request, part[0], one, params)
            self.settle(shape)
        except Refusal as found:
            self.leave()
            if one.code in found.codes and found.misfits == one.misfits:
                return Outcome(copied=self.copied)
            if one.code in SAYS and {*found.codes} <= {*SAYS} and not one.misfits and not found.misfits:
                raise Skip("a row can be refused for two reasons, and Postgres gives the other one") from None
            raise generate.Different(f"Postgres says {found} {found.misfits or ''}, and the reference says {one.code or 'it works'} {one.misfits or ''}") from None
        except BaseException:
            self.leave()
            raise
        if one.code:
            self.leave()
            raise generate.Different(f"Postgres carries it out, and the reference refuses it with {one.code} {one.misfits or ''}")
        self.send("commit")
        self.compare_rows(shape, one.dump)
        return Outcome(absent=self.absent, copied=self.copied)

    @staticmethod
    def parts(request):
        """Each list of changes, and each other statement by itself."""
        found = []
        for tree in request:
            if found and is_change(tree) and is_change(found[-1][0]):
                found[-1].append(tree)
            else:
                found.append([tree])
        return found

    def settle(self, shape):
        """Postgres can wait with links and unique rules until here, which is the end of the request."""
        try:
            self.send("set constraints all immediate")
            if self.late:
                for table in shape.tables.values():
                    self.add_uniques(table)
        except SqlError as error:
            raise refusal(error) from None

    def compare_rows(self, shape, dump):
        found = {}
        for table in shape.tables.values():
            columns = [c for f, kind in table.fields.items() for c, _ in columns_of(f, kind)]
            found[table.name] = []
            for id, *values in self.send(f"select {', '.join(quoted(c) for c in ['id', *columns])} from {quoted(table.name)}"):
                row, values = {"id": id}, iter(values)
                for f, kind in table.fields.items():
                    row[f] = self.read(kind, values)
                found[table.name].append(row)
        ours, theirs = generate.saved(dump, shape.floats), generate.saved(found, shape.floats)
        if ours != theirs:
            wrong = next(name for name in [*ours, *theirs] if ours.get(name) != theirs.get(name))
            raise generate.Different(f"Postgres has other rows in {wrong}. It has {found.get(wrong)}, and the reference has {dump.get(wrong)}")

    @staticmethod
    def read(kind, values):
        word, details = kind
        if word == "row" and len(details) > 1:
            table, id = next(values), next(values)
            return id and {"table": table, "id": id}
        value = next(values)
        return value if word in ("row", "enum") else decode(f"decimal({details})" if word == "decimal" else word, value)

    # Inserts, updates, deletes and reads

    def row_statement(self, shape, request, tree, one, params):
        """What a statement does to the rows is tested elsewhere, so an update only copies it. An insert leaves out what the
        request leaves out, so the default is Postgres's own. A delete leaves the links to Postgres."""
        at = next(i for i, x in enumerate(request) if x is tree)
        earlier, now = (self.start_of(shape, request, end, params) for end in (at, at + 1))
        before, after = self.so_far(earlier, params).dump if at else self.db.dump(), self.so_far(now, params)
        if by_rows(after.code, after.misfits):
            raise generate.Different(f"Postgres has carried out the changes that the reference refuses with {after.code} {after.misfits or ''}")
        if isinstance(tree, t.Select):
            if after.code:
                raise Skip("a refused read isn't sent to Postgres")
            if at == len(request) - 1 and one.answer:
                self.compare_read(shape, tree, one, before, params)
            return
        table = shape.tables[tree.table]
        try:
            if isinstance(tree, t.Delete):
                self.delete(shape, table, tree, before, after, params, earlier)
            elif after.code and (at < len(request) - 1 or not isinstance(tree, t.Insert)):
                raise Skip("a refused update isn't sent to Postgres" if at == len(request) - 1 else "it only works together with what comes after it")
            elif after.code == "id_taken":
                raise Skip("Postgres forgets the IDs of deleted rows")
            elif after.code:
                self.try_insert(table, tree, params, shape)
                raise generate.Different(f"Postgres takes an insert that the reference refuses with {after.code}.")
            elif isinstance(tree, t.Insert):
                given = {name for name, _, _ in tree.sets}
                old = {row["id"] for row in before[table.name]}
                (row,) = [row for row in after.dump[table.name] if row["id"] not in old]
                self.insert(table, row, [f for f in table.fields if f in given])
            else:
                self.patch(shape, before, after.dump)
        except SqlError as error:
            if after.code:
                raise refusal(error) from None
            if "duplicate key" in str(error):       # A pair that goes both ways is a unique index there, and that never waits.
                raise Waits from None
            raise

    def start_of(self, shape, request, end, params):
        """The first statements of a request, so the reference can say what rows they leave. It looks at unique rules once a request
        ends, and two rows that clash here might still be put right. So this drops the rules if they're in the way."""
        start = request[:end]
        found = self.so_far(start, params) if 0 < end < len(request) else None
        if found and found.code == "unique_clash" and not found.misfits:
            start += tuple(s.Alter(0, 0, table.name, 0, (s.Edit(0, 0, "drop unique", names=names),)) for table in shape.tables.values() for names in table.uniques)
        return start

    def so_far(self, request, params):
        """What the reference says to the start of a request. Nothing is kept."""
        start = self.db.state
        found = ask(self.db, request, params)
        self.db.state = start
        return found

    def try_insert(self, table, tree, params, shape=None):
        """An insert that should be refused. Its values have to be plain, because there's no row to copy them from."""
        columns = []
        for f, _, value in tree.sets:
            kind = table.fields.get(f, ("id", ()))
            if isinstance(value, t.Param):
                value = params[value.name]
            elif isinstance(value, t.Literal):
                if value.kind == "number" and kind[0] in ("decimal", "float") and re.fullmatch("-?[0-9]+", value.value) and not -2**63 <= int(value.value) < 2**63:
                    raise Skip("Postgres takes a whole number that's too big for an int")
                value = value.value
            else:
                raise Skip("a refused insert only goes to Postgres if its values are plain")
            if isinstance(value, dict) and kind[0] == "row":
                if len(kind[1]) > 1:
                    raise Skip("Postgres has no reference to several tables, so it can't miss the row one points at")
                value = value["id"].lower()
            # Text for a JSON field is JSON already, so quoting it would make any text fit.
            kept = (value,) if kind[0] == "json" and isinstance(value, str) else self.engine.saved(value, kind)
            columns += zip((c for c, _ in columns_of(f, kind)), kept)
        self.send(f"insert into {quoted(table.name)} ({', '.join(quoted(c) for c, _ in columns)}) "
                  f"values ({', '.join('null' if v is None else self.engine.literal(str(v)) for _, v in columns)})")
        self.settle(shape)

    def insert(self, table, row, fields):
        columns = [("id", row["id"])]
        for f in fields:
            kind = table.fields[f]
            columns += zip((c for c, _ in columns_of(f, kind)), self.engine.saved(row[f], kind))
        self.do(f"insert into {quoted(table.name)} ({', '.join(quoted(c) for c, _ in columns)}) values ({', '.join(self.engine.literal(v) for _, v in columns)})")

    def patch(self, shape, before, after):
        """Makes the rows the same as the reference's."""
        for table in shape.tables.values():
            old, new = ({row["id"]: row for row in rows.get(table.name, ())} for rows in (before, after))
            if gone := old.keys() - new.keys():
                self.send(f"delete from {quoted(table.name)} where id in ({', '.join(map(self.engine.literal, gone))})")
            for id in new.keys() & old.keys():
                fields = [f for f in table.fields if old[id][f] != new[id][f]]
                sets = [f"{quoted(c)} = {self.engine.literal(v)}" for f in fields
                        for (c, _), v in zip(columns_of(f, table.fields[f]), self.engine.saved(new[id][f], table.fields[f]))]
                if sets:
                    self.send(f"update {quoted(table.name)} set {', '.join(sets)} where id = {self.engine.literal(id)}")

    def delete(self, shape, table, tree, before, after, params, earlier):
        find = t.Select(0, 0, False, (t.Column(generate.name("id"), "id", 0),), t.Source(0, 0, "table", tree.table, 0), None, 0, tree.where, (), None, (), None, None)
        found = self.so_far((*earlier, find), params)
        if found.code or after.code and after.code != "delete_blocked":
            raise Skip("a refused delete only goes to Postgres if a link blocks it")
        links = [(x, f, kind[1]) for x in shape.tables.values() for f, kind in x.fields.items() if kind[0] == "row"]
        reached = {table.name}
        while more := {x.name for x, f, targets in links if x.on_delete[f] == "cascade" and reached & set(targets)} - reached:
            reached |= more
        if any(len(targets) > 1 and reached & set(targets) for _, _, targets in links):
            if after.code:
                raise Skip("Postgres has no reference to several tables, so nothing blocks the delete")
            self.absent |= dict.fromkeys(self.delete_rules, COPIED)
            self.copied += 1
            return self.patch(shape, before, after.dump)
        ids = [row[0] for row in found.answer.rows.first()]
        if ids:
            self.send(f"delete from {quoted(table.name)} where id in ({', '.join(self.engine.literal(str(id)) for id in ids)})")
        if after.code:
            self.settle(shape)
            raise generate.Different("Postgres lets a delete through that the reference says is blocked.")

    def compare_read(self, shape, tree, one, rows, params):
        floats = [v for table in rows.values() for row in table for v in row.values() if isinstance(v, float)]
        self.send("savepoint reading")
        try:
            query = translate(said((tree,)), used((tree,), params), shape.tables, "postgres",
                              even_floats=all(v * 1024 == int(v * 1024) if abs(v) < 1e9 else False for v in floats))
            found = self.checks.run_sql(Case(shape.trees()[0], rows, (tree,), params), one, query)
        except Skip as why:
            found = f"skipped because {why}"
        except Disagree as error:
            raise generate.Different(str(error)) from None
        except SqlError as error:
            found = self.checks.sql_refused(str(error))
        self.send("rollback to savepoint reading")
        self.reads[found] += 1

    # Tables

    def type_of(self, kind):
        return f"numeric(40, {kind[1]})" if kind[0] == "decimal" else self.engine.types["text" if kind[0] in ("row", "enum") else kind[0]]

    def scope(self, table):
        name = quoted(table.name)
        return Scope(Sql(f'{name}."id"', "row", tables=(table.name,), alias=name), None, None)

    def default(self, shape, table, f):
        """A field's default as SQL."""
        to_sql, (word, details) = Translator(shape.tables, {}, "postgres"), table.fields[f]
        value = to_sql.value(table.defaults[f], self.scope(table))
        return to_sql.become(value, Sql("", word, places=details if word == "decimal" else None, choices=details if word == "enum" else ())).code

    def condition(self, shape, table, check):
        return Translator(shape.tables, {}, "postgres").condition(check, self.scope(table))

    def add_column(self, shape, table, f):
        """The part of a new field that `create table` and `add column` share."""
        default = f" default ({self.default(shape, table, f)})" if f in table.defaults else ""
        return [f"{quoted(c)} {self.type_of(table.fields[f])}{default}" for c, _ in columns_of(f, table.fields[f])]

    def create(self, shape, table):
        columns = ['"id" text collate "C" primary key', *(c for f in table.fields for c in self.add_column(shape, table, f))]
        self.do(f"create table {quoted(table.name)} ({', '.join(columns)})")

    def alter(self, table, what):
        self.do(f"alter table {quoted(table.name)} {what}")

    def add_rules(self, shape, table):
        """Every rule a table has, once its rows are there. Postgres looks at all of them again. Unique rules might have to wait."""
        for f, (word, details) in table.fields.items():
            names = [quoted(c) for c, _ in columns_of(f, table.fields[f])]
            if f not in table.optional:
                for name in names:
                    self.alter(table, f"alter column {name} set not null")
            if word == "enum":
                self.alter(table, f"add constraint {quoted(f'choices of {f}')} check ({names[0]} in ({', '.join(map(self.engine.literal, details))}))")
            # A table that a later statement makes isn't there yet. The reference can't say what comes between, so such a request is skipped.
            if word == "row" and len(details) == 1 and details[0] in shape.tables:
                rule = {"restrict": "no action"}.get(table.on_delete[f], table.on_delete[f])
                self.alter(table, f"add foreign key ({names[0]}) references {quoted(details[0])} on delete {rule} deferrable initially deferred")
        for n, check in enumerate(table.checks):
            self.alter(table, f'add constraint "rule {n}" check ({self.condition(shape, table, check)})')
        if not self.late:
            self.add_uniques(table)
        for _, fields, down in table.indexes:
            columns = [quoted(c) + (" desc" if f in down else "") for f in fields for c, _ in columns_of(f, table.fields[f])]
            self.do(f"create index on {quoted(table.name)} ({', '.join(columns)})")

    def add_uniques(self, table):
        for names in table.uniques:
            if self.pair(table, names):
                self.do(f"create unique index on {quoted(table.name)} ({', '.join(f'({k})' for k in self.keys(table, names))})")
            else:
                self.alter(table, f"add unique ({', '.join(self.keys(table, names))}) deferrable initially deferred")

    def drop_rules(self, table):
        name = self.engine.literal(quoted(table.name))
        rules = self.column(f"select conname from pg_constraint where conrelid = {name}::regclass and contype in ('c', 'f', 'u')")
        # A rule's own index goes when the rule does.
        indexes = self.column(f"select indexrelid::regclass from pg_index where indrelid = {name}::regclass and not indisprimary "
                              "and not exists (select from pg_constraint where conindid = indexrelid and contype = 'u')")
        with self.together():
            for rule in rules:
                self.alter(table, f'drop constraint "{rule}"')
            for index in indexes:
                self.do(f"drop index {index}")
            for f in table.fields:
                for c, _ in columns_of(f, table.fields[f]):
                    self.alter(table, f"alter column {quoted(c)} drop not null")

    @staticmethod
    def pair(table, names):
        return table.ends and table.ends[2] and set(table.ends[:2]) <= set(names)

    def keys(self, table, names):
        """What a unique rule compares. A pair is the smaller end, then the larger one."""
        ends = [quoted(f) for f in table.ends[:2]] if self.pair(table, names) else []
        rest = [quoted(c) for f in names if quoted(f) not in ends for c, _ in columns_of(f, table.fields[f])]
        return [f"least({', '.join(ends)})", f"greatest({', '.join(ends)})", *rest] if ends else rest

    # A list of changes

    def list(self, shape, changes, place):
        """Moves the rows one change at a time with no rules in the way, then adds the rules the list ends with. Every row has to
        suit those. `place` is how many changes the request had before."""
        try:
            self.send("savepoint before")
            self.send("set constraints all immediate")
        except SqlError as error:
            if "duplicate key" in str(error):
                raise Waits from None
            if "violates foreign key constraint" not in str(error):
                raise
            raise Skip("Postgres looks at links before it changes a table, and Hemolith can wait") from None
        steps = [shape]
        for change in changes:
            steps.append(steps[-1].after(change))
        if any(map(alike, steps)):
            raise Skip(ALIKE)
        self.losing(steps, changes)
        last, started = steps[-1], {table.made: table for table in shape.tables.values()}
        touched = {table.made for a, b in zip(steps, steps[1:]) for table in b.tables.values() if self.differs(a, table)}
        for made in touched & started.keys():
            self.drop_rules(started[made])
        notes = Notes()
        for i, change in enumerate(changes, 1):
            there = self.carry_out(steps[i - 1], steps[i], change, i, notes)
            if not there or isinstance(change, s.Alter) and change.edits[0].what.endswith(" ends") and not self.shows(steps, changes, i - 1):
                self.absent[place + i - 1] = NOTHING_THERE
            if isinstance(change, s.Alter) and change.edits[0].what == "set on delete":
                self.delete_rules.append(place + i - 1)
        for (number, f), places in notes.deletes.items():
            if any(table.made == number and len(table.fields[f][1]) > 1 for table in last.tables.values()):
                self.absent |= {place + i - 1: SEVERAL_TABLES for i in places}
        tables = [table for table in last.tables.values() if table.made in touched]
        self.look(last, tables, notes)
        with self.together():
            for table in tables:
                self.add_rules(last, table)
        self.send("set constraints all deferred")

    @staticmethod
    def differs(shape, table):
        """Whether a table has changed, apart from the names of the tables it points at."""
        old = next((x for x in shape.tables.values() if x.made == table.made), None)
        return old is None or replace(old, ways={}) != replace(table, ways={})

    def losing(self, steps, changes):
        """Postgres drops a field or a table without asking, so this asks it first for rows, or for values in the field. A new field has
        nothing to lose, and dropping a table covers whatever the list took from it before."""
        started = {table.made: table for table in steps[0].tables.values()}
        names = {(made, f): f for made, table in started.items() for f in table.fields}     # what each field was called to begin with
        lost = set()        # (table, field), or None for the whole table
        for shape, change in zip(steps, changes):
            table = shape.tables.get(getattr(change, "table", None))
            e = change.edits[0] if isinstance(change, s.Alter) else None
            if isinstance(change, s.DropTable):
                lost = {x for x in lost if x[0] != table.made} | (set() if change.sure else {(table.made, None)})
            elif e and e.what in ("rename column", "drop column"):
                name = names.pop((table.made, e.name), None)
                if name and e.what == "rename column":
                    names[table.made, e.to] = name
                elif name and not e.sure:
                    lost.add((table.made, name))
        for made, name in lost:
            table = started.get(made)
            what = table and (quoted(columns_of(name, table.fields[name])[0][0]) if name else "*")
            if table and self.column(f"select count({what}) from {quoted(table.name)}") != ["0"]:
                raise Refusal("loses_data")

    def carry_out(self, before, after, change, i, notes):
        """One change to the columns and the values in them. Gives False if there was nothing to do. Rules wait until the end."""
        if isinstance(change, t.Create):
            self.create(after, after.tables[change.table])
            return True
        if isinstance(change, s.DropTable):
            for table in after.tables.values():
                self.lose_links(before.tables[table.name], change.table, i, notes)
            self.send(f"drop table {quoted(change.table)} cascade")
            return True
        if isinstance(change, s.AlterType) and change.edit.what != "rename to":
            users = [(table, f) for table in after.tables.values() for f, name in table.enums.items() if name == change.type]
            for table, f in users:
                self.choices(before.tables[table.name], table, f, change.edit, i, notes)
            return bool(users)
        if not isinstance(change, s.Alter):
            return isinstance(change, (t.CreateIndex, s.DropIndex))
        e, table = change.edits[0], before.tables[change.table]
        new = after.tables[e.to if e.what == "rename to" else change.table]
        key, ages, asked = (table.made, e.name), notes.ages.setdefault(table.made, [0] * len(table.uniques)), notes.asked(table)

        def build_again(touched):
            ages[:] = [i if touched(names) else age for names, age in zip(table.uniques, ages, strict=True)]
        match e.what:
            case "add column":
                f = e.value.name
                for column in self.add_column(after, new, f):
                    self.alter(table, f"add column {column}")
                notes.added[table.made, f] = i
                asked += [notes.next() for _ in e.value.checks]
                if e.value.unique:
                    ages.append(i)
            case "drop column":
                for c, _ in columns_of(e.name, table.fields[e.name]):
                    self.alter(table, f"drop column {quoted(c)}")
                notes.forget(key)
            case "rename to":
                self.rename_table(after, table, new)
            case "rename column" if e.to != e.name:
                for (old, _), (now, _) in zip(columns_of(e.name, table.fields[e.name]), columns_of(e.to, table.fields[e.name])):
                    if quoted(old) != quoted(now):
                        self.alter(table, f"rename column {quoted(old)} to {quoted(now)}")
                notes.rename(table.made, e.name, e.to)
            case "type":
                self.convert(after, table, new, e.name, i, notes)
                if self.written_again(table, new, e.name):      # Otherwise no value changes, so no unique rule has to look again.
                    notes.ask(table, lambda check: e.name in self.words(check))
                    build_again(lambda names: e.name in names)
                elif table.fields[e.name][0] == "enum" and set(table.fields[e.name][1]) - set(new.fields[e.name][1]):
                    self.ask_between(table, e.name, notes)
            case "set default":
                self.set_default(after, new, e.name)
            case "drop default":
                self.alter(table, f"alter column {quoted(columns_of(e.name, table.fields[e.name])[0][0])} drop default")
            case "drop optional" if e.name in table.optional:
                notes.required[key] = i
            case "set on delete":
                notes.deletes.setdefault(key, []).append(i)
            case "add value" | "rename value" | "drop value":
                self.choices(table, new, e.name, e, i, notes)
            case "add unique":
                ages.append(i)
            case "drop unique":
                del ages[next(n for n, names in enumerate(table.uniques) if sorted(names) == sorted(e.names))]
            case "add check":
                asked.append(notes.next())
            case "drop constraint" if (rule := table.names[e.name])[0] in table.uniques:
                del ages[[n for n, names in enumerate(table.uniques) if names == rule[0]][rule[1]]]     # A list can have the same one twice.
            case "drop check" | "drop constraint":
                rule, before = (bare(e.value), 0) if e.value else table.names[e.name]
                del asked[[n for n, check in enumerate(table.checks) if bare(check) == rule][before]]
            case "add ends" | "drop ends" if e.value.both_ways:
                build_again(lambda names: {e.value.a, e.value.b} <= set(names))
        if e.what in ("add ends", "drop ends"):
            return e.value.both_ways
        return e.what not in ABSENT

    def shows(self, steps, changes, i):
        """Whether Postgres has something for a pair that starts or stops going both ways. That's a unique rule on it, which it only gets once
        the list ends. So the rule has to be there by then, and the pair as this change left it."""
        change, *later = changes[i:]
        e, made = change.edits[0], steps[i].tables[change.table].made
        ends = {e.value.a, e.value.b}
        for shape, x in zip(steps[i + 1:], later):
            if isinstance(x, s.Alter) and x.edits[0].what == "rename column" and shape.tables[x.table].made == made:
                ends = {x.edits[0].to if name == x.edits[0].name else name for name in ends}
        return any(bool(self.pair(table, names)) == (e.what == "add ends") for table in steps[-1].tables.values() if table.made == made
                   for names in table.uniques if ends <= set(names))

    def lose_links(self, table, gone, i, notes):
        """Clears the links to a table that's about to go. If their field stays, dropping the table is what spoiled them."""
        for f, (word, details) in table.fields.items():
            if word == "row" and gone in details:
                columns = [quoted(c) for c, _ in columns_of(f, (word, details))]
                there = f"{columns[-1]} is not null" + (f" and {columns[0]} = '{gone}'" if len(details) > 1 else "")
                for id in self.column(f"select id from {quoted(table.name)} where {there}"):
                    notes.unfits.setdefault((table.made, f), {})[id] = i, None
                self.send(f"update {quoted(table.name)} set {', '.join(f'{c} = null' for c in columns)} where {there}")

    def rename_table(self, after, table, new):
        if quoted(new.name) != quoted(table.name):
            self.alter(table, f"rename to {quoted(new.name)}")
        for other in after.tables.values():
            for f, kind in other.fields.items():
                if kind[0] == "row" and len(kind[1]) > 1 and new.name in kind[1]:
                    column = quoted(columns_of(f, kind)[0][0])
                    self.send(f"update {quoted(other.name)} set {column} = '{new.name}' where {column} = '{table.name}'")

    def set_default(self, shape, table, f):
        if f in table.defaults:
            self.alter(table, f"alter column {quoted(f)} set default ({self.default(shape, table, f)})")

    def replace_values(self, table, f, fits, value, type, i, notes):
        """Gives a column another type. A value that doesn't fit is noted and left out, because its field might not last."""
        column = quoted(f)
        for id in self.column(f"select id from {quoted(table.name)} where not ({fits})"):
            notes.unfits.setdefault((table.made, f), {})[id] = i, None
        self.alter(table, f"alter column {column} type {type} using case when {fits} then {value} end")

    def choices(self, table, new, f, e, i, notes):
        word, column = self.engine.literal, quoted(f)
        if e.what == "drop value" or e.what == "rename value" and e.to != e.choice:
            self.ask_between(table, f, notes)
        value = f"case when {column} = {word(e.choice)} then {word(e.to)} else {column} end" if e.what == "rename value" else column
        fits = f"{column} <> {word(e.choice)}" if e.what == "drop value" else "true"
        self.alter(table, f"alter column {column} drop default")
        self.replace_values(table, f, fits, value, self.type_of(("enum", ())), i, notes)
        if f in new.defaults:
            self.alter(table, f"alter column {column} set default {word(new.defaults[f].value)}")

    def convert(self, shape, table, new, f, i, notes):
        (old, before), (to, after) = table.fields[f], new.fields[f]
        column, limit = quoted(f), f"abs({quoted(f)}::numeric) * 1{'0' * after if to == 'decimal' else ''} <= {MOST_DECIMAL}"
        if old == "row":
            return self.point_at(shape, table, f, before, after, i, notes)
        fits = {("int", "decimal"): limit, ("decimal", "decimal"): f"{column} = round({column}, {after or 0}) and {limit}" if to == "decimal" else "",
                ("decimal", "int"): f"{column} = trunc({column}) and {column} between {-2**63} and {2**63 - 1}",
                # A float8 becomes a numeric with only 15 digits, so it has to go back to a bigint. The largest one can't.
                ("int", "float"): f"case when {column}::float8 < {2**63} then {column}::float8::bigint = {column} else false end",
                ("enum", "enum"): f"{column} in ({', '.join(map(self.engine.literal, after)) or 'null'})" if to == "enum" else ""}.get((old, to), "true")
        type = self.type_of((to, after))
        value = column if old == to != "decimal" else f"{column}::{type}"
        self.alter(table, f"alter column {column} drop default")
        self.replace_values(table, f, f"{column} is null or {fits}", value, type, i, notes)
        self.set_default(shape, new, f)

    def point_at(self, shape, table, f, before, after, i, notes):
        """Changes which tables a reference can point at. With several, its table is in a column of its own. A link that an earlier
        change took away comes back if its table does. Tables go by their numbers there, so a new name doesn't matter."""
        (*_, (id, _)), name = columns_of(f, ("row", before)), quoted(table.name)
        id, column, where = quoted(id), quoted(f"{f}_table"), f"{quoted(f'{f}_table')}" if len(before) > 1 else f"'{before[0]}'"
        fits = f"({where} in ({', '.join(f"'{x}'" for x in after)}))"
        number, lost = {x.name: x.made for x in shape.tables.values()}, notes.unfits.setdefault((table.made, f), {})
        back = {row: (x, target) for x in after for row, (_, was) in lost.items() if was and was[0] == number.get(x) for target in was[1:]}
        for row, x, target in self.send(f"select id, {where}, {id} from {name} where {id} is not null and not {fits}"):
            lost[row] = i, (number.get(x), target)
        text = self.engine.types["text"]
        if len(before) == 1 and len(after) > 1:
            self.alter(table, f"add column {column} {text}")
            self.send(f"update {name} set {column} = '{before[0]}' where {id} is not null")
        self.alter(table, f"alter column {id} type {text} using case when {fits} then {id} end")
        if len(after) > 1:
            self.alter(table, f"alter column {column} type {text} using case when {fits.replace(where, column)} then {column} end")
        elif len(before) > 1:
            self.alter(table, f"drop column {column}")
        now = quoted(columns_of(f, ("row", after))[-1][0])
        if now != id:
            self.alter(table, f"rename column {id} to {now}")
        for row, (x, target) in back.items():
            del lost[row]
            self.send(f"update {name} set {now} = '{target}'{f", {column} = '{x}'" if len(after) > 1 else ''} where id = '{row}'")

    def ask_between(self, table, f, notes):
        """A choice of f has gone or has another name. So a check that compares f with another enum can have another answer, unless both
        use the same type and change together."""
        own = table.enums.get(f)
        others = {x for x, (word, _) in table.fields.items() if x != f and word == "enum" and (own is None or table.enums.get(x) != own)}
        notes.ask(table, lambda check: f in self.words(check) and others & set(self.words(check)))

    @staticmethod
    def words(check):
        """Every word in a check, apart from the quoted text. `date '2020-01-01'` has the word `date`, which could be a field too."""
        return re.findall(r"\w+", re.sub("'(?:[^']|'')*'", " ", write(check)))

    @staticmethod
    def written_again(table, new, f):
        """Whether a change of type means writing the field again in every row, as `one-rewrite` says in readings.md."""
        (old, before), (to, after), names = table.fields[f], new.fields[f], (table.enums.get(f), new.enums.get(f))
        if old == to == "row":
            return before != after and 1 in (len(before), len(after))
        if old == to == "enum" and names == (None, None):
            kept = [c for c in before if c in after]
            return not kept or kept != list(after)[:len(kept)]
        return (old, before) != (to, after) or names[0] != names[1]

    # The end of a list

    def look(self, shape, tables, notes):
        """Asks Postgres which rows don't suit the structure, in the order `first-problem` gives in readings.md."""
        made = {table.made: table for table in tables}
        empty = [i for (number, f), i in notes.added.items() if number in made and f in made[number].fields and f not in made[number].optional
                 and self.missing(made[number], f, notes)]
        if empty:
            raise Refusal("not_empty")
        for table in sorted(tables, key=lambda table: table.made):
            wrong = []
            for n, f in enumerate(table.fields):
                lost = {}
                for id, (i, _) in notes.unfits.get((table.made, f), {}).items():
                    lost.setdefault(i, []).append(id)
                wrong += [(i, n, ids) for i, ids in lost.items()]
                lost = [] if f in table.optional else self.missing(table, f, notes)
                wrong += [(notes.required[table.made, f], n, lost)] if lost else []
            if wrong:
                self.refuse("does_not_fit", table, min(wrong)[-1])
        rules = [(age, at, n, table, names) for at, (number, table) in enumerate(made.items()) if number in notes.ages
                 for n, (names, age) in enumerate(zip(table.uniques, notes.ages[number], strict=True)) if age]
        for *_, table, names in sorted(rules, key=lambda rule: rule[:3]):
            self.look_unique(table, names)
        asked = [(min(filter(None, times)), number) for number, times in notes.checks.items() if number in made and any(times)]
        for _, number in sorted(asked):
            for check, time in zip(made[number].checks, notes.checks[number], strict=True):
                if time:
                    self.look_check(shape, made[number], check)

    def missing(self, table, f, notes):
        column = quoted(columns_of(f, table.fields[f])[-1][0])
        unfit = notes.unfits.get((table.made, f), {})
        return [id for id in self.column(f"select id from {quoted(table.name)} where {column} is null") if id not in unfit]

    def look_unique(self, table, names):
        keys = ", ".join(self.keys(table, names))
        there = " and ".join(f"{quoted(c)} is not null" for f in names for c, _ in columns_of(f, table.fields[f]))
        rows = self.send(f"select first, id from (select id, first_value(id) over (partition by {keys} order by id) as first "
                         f"from {quoted(table.name)} where {there}) q where first <> id order by first, id")
        if rows:
            self.refuse("unique_clash", table, rows)

    def look_check(self, shape, table, check):
        """Postgres's decimals have far more digits. So it can say a check is false where Hemolith says the number is too big, and those
        are two different answers (see `clear-no-first`)."""
        unsure = Skip("Postgres can't say which rows have arithmetic that's too big")
        self.send("savepoint checking")
        try:
            false = f"select id from {quoted(table.name)} where ({self.condition(shape, table, check)}) is false"
            wrong, big = self.column(false), self.too_big(shape, table, check)
            if wrong and big and self.column(f"{false} and ({' or '.join(big)})"):
                raise unsure
        except SqlError as error:
            if not re.search("out of range|overflow|underflow", str(error)):
                raise
            raise unsure from None
        if wrong:
            self.refuse("check_failed", table, wrong)

    def too_big(self, shape, table, check):
        """When each step of a check's arithmetic is too big for a decimal, as SQL."""
        steps = [replace(x, rest=x.rest[:n]) for x in generate.nodes(check) if isinstance(x, t.Arithmetic) for n in range(1, len(x.rest) + 1)]
        values = [Translator(shape.tables, {}, "postgres").value(step, self.scope(table)) for step in steps]
        return [f"abs({value.code}) * 1{'0' * (value.places or 0)} > {MOST_DECIMAL}" for value in values if value.kind == "decimal"]

    @staticmethod
    def refuse(code, table, found):
        found = sorted(found)
        raise Refusal(code, misfits={"table": table.name, "count": len(found), "pairs" if isinstance(found[0], list) else "first": found[:10]})


class Notes:
    """What a list has to show about the rows once it ends. A field goes by its table's number and its own name."""

    def __init__(self):
        self.added, self.required = {}, {}      # field to the change that did it
        self.unfits = {}        # field to the rows it lost a value in, each with the change that took it, and what a link pointed at
        self.deletes = {}       # reference to the changes that set its delete rule
        self.ages = {}          # table's number to the change that made each of its unique rules, or 0 for one that was there
        self.checks = {}        # table's number to when each of its checks was first asked for, or 0 for one that doesn't have to be
        self.count = 0

    def next(self):
        self.count += 1
        return self.count

    def asked(self, table):
        return self.checks.setdefault(table.made, [0] * len(table.checks))

    def ask(self, table, wanted):
        """Notes the checks that `wanted` picks. One that's asked for twice keeps its first place."""
        self.asked(table)[:] = [time or (self.next() if wanted(check) else 0) for check, time in zip(table.checks, self.asked(table), strict=True)]

    def parts(self):
        return self.added, self.required, self.unfits, self.deletes

    def forget(self, key):
        for part in self.parts():
            part.pop(key, None)

    def rename(self, made, old, new):
        for part in self.parts():
            if (made, old) in part:
                part[made, new] = part.pop((made, old))
