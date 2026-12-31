"""Reads `alter table`, `alter type`, `create type` and `drop`. `create table` and `create index` are in text.py.

Each change is an Edit, and it knows nothing about whether the tables can take it.
"""
from dataclasses import dataclass

from . import text as t


@dataclass(frozen=True)
class Edit(t.Tree):
    """One change. `what` says which, such as `rename column`, and the rest is only filled in where it means something."""
    what: str
    name: str = ""              # the field, rule or choice it's about. Empty means the table or type itself.
    to: str = ""                # a new name, a choice, or a delete rule
    choice: str = ""            # the choice that gets another name, or goes
    names: tuple = ()           # the fields of a unique rule
    value: object = None        # a NewField, a condition, a starting value or NewEnds
    sure: bool = False          # with data


@dataclass(frozen=True)
class Alter(t.Tree):
    table: str
    table_at: int
    edits: tuple


@dataclass(frozen=True)
class AlterType(t.Tree):
    type: str
    type_at: int
    edit: Edit


@dataclass(frozen=True)
class CreateType(t.Tree):
    type: str
    type_at: int
    choices: tuple      # (choice, where)


@dataclass(frozen=True)
class DropTable(t.Tree):
    table: str
    table_at: int
    sure: bool


@dataclass(frozen=True)
class DropType(t.Tree):
    type: str
    type_at: int


@dataclass(frozen=True)
class DropIndex(t.Tree):
    """By its name, or by its table and fields. Only the second way says whether it's a text index."""
    name: str | None
    table: str | None
    fields: tuple
    down: tuple
    text: bool = False


OWN = (Alter, AlterType, CreateType, DropTable, DropType, DropIndex)


def statement(p):
    at, word = p.now.at, p.take().word
    if word == "create":
        p.need("type")
        name = p.new_name("a type")
        p.need("as", "enum", "(")
        choices = p.several(p.choice)
        p.need(")")
        return CreateType(at, p.last_end, name.text, name.at, choices)
    if word == "drop":
        return drop(p, at)
    if p.eat("type"):
        name = p.name("a type")
        edit = type_edit(p)
        return AlterType(at, p.last_end, name.text, name.at, edit)
    if not p.eat("table"):
        p.fail("Use alter table or alter type.")
    table = p.name("a table")
    edits = p.several(lambda: table_edit(p))
    return Alter(at, p.last_end, table.text, table.at, edits)


def drop(p, at):
    if p.eat("table"):
        table = p.name("a table")
        sure = p.eat("with", "data")
        return DropTable(at, p.last_end, table.text, table.at, sure)
    if p.eat("type"):
        name = p.name("a type")
        return DropType(at, p.last_end, name.text, name.at)
    if p.eat("index"):
        if p.now.word == "on" and p.ahead(2).word == "(":       # so an index can be called `on`
            p.take()
            table = p.name("a table")
            fields, down = p.index_fields()
            return DropIndex(at, p.last_end, None, table.text, fields, down)
        name = p.name("an index")
        return DropIndex(at, p.last_end, name.text, None, (), ())
    if p.eat("text", "index", "on"):
        table = p.name("a table")
        return DropIndex(at, p.last_end, None, table.text, p.one_text_field(table), (), True)
    p.fail("Use drop table, drop type, drop index or drop text index on. A field or a rule goes with alter table.")


def edit(p, at, what, **more):
    return Edit(at, p.last_end, what, **more)


def one_choice(p):
    return p.choice()[0]


def type_edit(p):
    at = p.now.at
    if p.eat("rename", "to"):
        return edit(p, at, "rename to", to=p.new_name("a type").text)
    return choice_edit(p, at, "", "Use rename to, add value, rename value or drop value.")


def choice_edit(p, at, name, tip):
    if p.eat("add", "value"):
        return edit(p, at, "add value", name=name, to=one_choice(p))
    if p.eat("rename", "value"):
        old = one_choice(p)
        p.need("to")
        return edit(p, at, "rename value", name=name, choice=old, to=one_choice(p))
    if p.eat("drop", "value"):
        return edit(p, at, "drop value", name=name, choice=one_choice(p))
    p.fail(tip)


def table_edit(p):
    at, word = p.now.at, p.now.word
    if p.eat("alter", "column"):
        return field_edit(p, at, p.name("a field").text)
    if p.eat("rename", "to"):
        return edit(p, at, "rename to", to=p.new_name("a table").text)
    if p.eat("rename", "column"):
        name = p.name("a field").text
        p.need("to")
        return edit(p, at, "rename column", name=name, to=p.new_name("a field").text)
    if p.eat("set", "inverse"):
        return edit(p, at, "set inverse", to=p.new_name("the way back").text)
    if word == "add":
        return add(p, at)
    if word == "drop":
        return take_away(p, at)
    p.fail("Use add, drop, alter column, rename or set inverse.")


def add(p, at):
    p.take()
    if p.eat("column"):
        return edit(p, at, "add column", value=p.field())
    name = p.new_name("a rule").text if p.eat("constraint") else ""
    if p.now.word == "unique":
        p.take()
        return edit(p, at, "add unique", name=name, names=p.names())
    if p.now.word == "check":
        return edit(p, at, "add check", name=name, value=p.check()[0])
    if not name and p.now.word in ("from", "between"):
        return edit(p, at, "add ends", value=p.ends())
    if not name and p.eat("named", "by"):
        return edit(p, at, "add named by", name=p.name("a field").text)
    p.fail("After add, use column, unique, check, constraint, from, between or named by.")


def take_away(p, at):
    p.take()
    if p.eat("column"):
        name = p.name("a field").text
        return edit(p, at, "drop column", name=name, sure=p.eat("with", "data"))
    if p.eat("constraint"):
        return edit(p, at, "drop constraint", name=p.name("a rule").text)
    if p.eat("unique"):
        return edit(p, at, "drop unique", names=p.names())
    if p.now.word == "check":
        return edit(p, at, "drop check", value=p.check()[0])
    if p.now.word in ("from", "between"):
        ends = p.ends()
        if ends.inverse:
            p.fail("Name only the two ends, as in drop between a and b.", ends.inverse_at)
        return edit(p, at, "drop ends", value=ends)
    if p.eat("inverse"):
        return edit(p, at, "drop inverse")
    if p.eat("named", "by"):
        return edit(p, at, "drop named by", name=p.name("a field").text)
    p.fail("After drop, use column, constraint, unique, check, from, between, inverse or named by.")


def field_edit(p, at, name):
    if p.eat("type"):
        start = p.now.at
        kind, details = p.type()
        new = t.NewField(name, at, kind, details, start, False, False, None, (), None, 0, None, 0)
        return edit(p, at, "type", name=name, value=new)
    if p.eat("set", "default"):
        return edit(p, at, "set default", name=name, value=p.starting_value())
    if p.eat("set", "optional"):
        return edit(p, at, "set optional", name=name)
    if p.eat("set", "on", "delete"):
        return edit(p, at, "set on delete", name=name, to=p.delete_rule())
    if p.eat("set", "inverse"):
        return edit(p, at, "set inverse", name=name, to=p.new_name("the way back").text)
    for word in ("default", "optional", "inverse"):
        if p.eat("drop", word):
            return edit(p, at, f"drop {word}", name=name)
    return choice_edit(p, at, name, "After the field, use type, set, drop, add value, rename value or drop value.")
