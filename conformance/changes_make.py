"""Makes random tables and rows, and random requests that change their structure."""
import json
from collections import Counter
from dataclasses import replace

from . import generate
from .changes_case import NEXT, STATIC, Case, Made, by_rows, said, used, what
from .generate import lit, name, nodes, row_id
from .reference import structure_text as s
from .reference import text as t
from .reference.database import Database
from .reference.errors import Refused
from .shape import Shape, bare, is_change, join

# Every kind of change, and whether it looks at the rows that are there. Each has to work at least once and be refused at least
# once, and one that looks at rows has to be refused because of them.
KINDS = {
    "create table": False, "drop table": True, "rename to": False,
    "add column": True, "drop column": True, "rename column": False,
    "int to decimal": True, "int to float": True, "decimal to int": True, "decimal to decimal": True, "enum to enum": True,
    "reference to reference": True, "a type to itself": False, "any other type": False,
    "set default": False, "drop default": False, "set optional": False, "drop optional": True,
    "set on delete": False, "set inverse": False, "drop inverse": False, "set inverse of a pair": False, "drop inverse of a pair": False,
    "add value": False, "rename value": False, "drop value": True,
    "add unique": True, "add check": True, "drop unique": False, "drop check": False, "drop constraint": False,
    "add from": False, "add between": True, "drop from": False, "drop between": False, "add named by": False, "drop named by": False,
    "create index": False, "drop index": False,
    "create type": False, "drop type": False, "alter type rename to": False, "alter type add value": False,
    "alter type rename value": False, "alter type drop value": True}
NEVER_WORKS = {"any other type"}
# What a field with each type can become. Any other type only becomes itself.
TYPE_CHANGES = {"int": ("int to decimal", "int to float", "a type to itself"), "decimal": ("decimal to int", "decimal to decimal"),
                "enum": ("enum to enum",), "row": ("reference to reference",)}
# After a refusal with this code, what can give the list another problem of the same sort. Several of them show which one it's about.
MORE_OF = {"does_not_fit": ("drop optional", "drop optional", "set optional", "drop value", "rename value", "alter type drop value", "enum to enum",
                            "reference to reference"),
           "unique_clash": ("add unique", "add unique", "add unique", "a type to itself", "int to decimal", "enum to enum", "add between"),
           **dict.fromkeys(("check_failed", "divide_by_zero", "inexact", "number_overflow"), ("add check", "add check", "drop check", "int to decimal"))}


TYPES = {"Stage": ("open", "paid", "done"), "Grade": ("b", "a")}       # the two lists of choices generate.py uses
TABLES = ("Shop", "Trip", "Person", "Note", "Item", "Store", "Place", "Box")
FIELDS = ("colour", "stock", "level", "grade", "total", "label", "since", "extra", "name", "cost", "date", "time")    # The last two are in checks as well.
WAYS = ("others", "links", "peers", "back", "near", "pals")
CONVERTS = {("int", "decimal"), ("int", "float"), ("decimal", "int")}


def kind_of(atom, shape):
    """What one change counts as."""
    match atom:
        case s.Alter():
            e = atom.edits[0]
            if e.what == "type":
                table = shape.tables.get(atom.table)
                old, new = table.fields[e.name][0], "row" if e.value.type == "references" else "enum" if e.value.type == "named" else e.value.type
                if old == new:
                    return {"decimal": "decimal to decimal", "enum": "enum to enum", "row": "reference to reference"}.get(old, "a type to itself")
                return f"{old} to {new}" if (old, new) in CONVERTS else "any other type"
            if e.what in ("add ends", "drop ends"):
                return f"{e.what[:-5]} {'between' if e.value.both_ways else 'from'}"
            return e.what + (" of a pair" if e.what.endswith("inverse") and not e.name else "")
    return what(atom)


class Maker(generate.Maker):
    """Builds requests a statement at a time. The reference says whether each one works so far, so most requests do, and one that
    doesn't has a single thing wrong with it."""

    def __init__(self, seed, simple=False):
        """`simple` leaves out what Postgres can't do the same way."""
        super().__init__(seed, nul=not simple, search=False)      # Postgres has no vectors, and its text indexes are another thing.
        self.simple, self.done, self.spoilt, self.next = simple, Counter(), Counter(), []
        self.last, self.stay = None, False      # the table and field that changed last, and whether the next change is about them too
        self.retyped = False    # whether that field is new, or has just got another type
        self.trouble = None     # the code the list is refused with so far, or one it should get
        self.piling = False     # whether this request is a list with as many problems as it can get

    def case(self):
        tables, rows = self.data()
        tables, self.rows = self.with_types(tables), self.with_many(tables, self.with_swapped(tables, self.with_huge(tables, rows)))
        self.shape, self.params, self.free = Shape.of(tables), {}, self.rng.sample(range(100, 1000), 200)
        self.model = self.shape.tables
        self.known = self.rows_by_table()
        self.db, case = Database(most_work=30_000), Case(tables, self.rows, (), {})
        self.db.open(case.schema, self.rows)
        requests, made, self.last, self.retyped = [], [], None, False
        for _ in range(self.pick([1, 2, 2, 3, 3])):
            request, *what = self.requested()
            requests += [NEXT, *request]
            made.append(Made(*what))
        return replace(case, request=tuple(requests[1:]), params=self.params, made=tuple(made))

    def with_types(self, tables):
        """Gives some enum fields a type with a name, so two tables can share one."""
        if self.chance(0.3):
            return tables
        types = [s.CreateType(0, 0, word, 0, tuple((c, 0) for c in choices)) for word, choices in TYPES.items()]
        by_choices = {tuple((c, 0) for c in choices): word for word, choices in TYPES.items()}

        def typed(f):
            word = f.type == "enum" and by_choices.get(f.details)
            return replace(f, type="named", details=((word, 0),)) if word and self.chance(0.6) else f
        return (*types, *(replace(x, fields=tuple(map(typed, x.fields))) if isinstance(x, t.Create) else x for x in tables))

    def with_huge(self, tables, rows):
        """Puts a number in that only some types can hold, if the rules let it."""
        found = [(name, i, f) for name, table in self.model.items() for i in range(len(rows[name])) for f, kind in table.fields.items()
                 if kind[0] in ("int", "decimal") and f != "toll"]
        if not found or self.chance(0.6):
            return rows
        table, i, f = self.pick(found)
        kind, places = self.model[table].fields[f]
        number = self.pick(["9223372036854775807", "9007199254740993", "-9007199254740993"])
        if kind == "decimal":       # The first two don't fit an int, and the last one only just does.
            number = self.pick(["9223372036854775808", "-9223372036854775809", number]) + ("." + "0" * int(places) if int(places) else "")
        new = rows | {table: [row | {f: number} if n == i else row for n, row in enumerate(rows[table])]}
        return self.if_they_fit(tables, new, rows)

    def with_swapped(self, tables, rows):
        """Sometimes adds a link the other way round. It's only the same pair if the table starts to go both ways."""
        found = [(name, row, a, b) for name, table in self.model.items() for row in rows[name] for a, k in table.fields.items() for b, other in table.fields.items()
                 if a < b and k[0] == "row" and len(k[1]) == 1 and k == other and not {a, b} & table.optional and row[a] != row[b]]
        if not found or self.chance(0.2):
            return rows
        name, row, a, b = self.pick(found)
        new = row | {"id": row_id(self.next_id), a: row[b], b: row[a]}
        self.next_id += 1
        return self.if_they_fit(tables, rows | {name: [*rows[name], new]}, rows)

    def with_many(self, tables, rows):
        """Sometimes gives a table more rows than a refusal lists. Links aren't copied, because their routes add up quickly."""
        found = [name for name, table in self.model.items() if rows[name] and not any(k[0] == "row" for k in table.fields.values())]
        if not found or self.chance(0.85):
            return rows
        table, more = self.pick(found), []
        for _ in range(self.pick([10, 11, 12])):
            more.append(self.pick(rows[table]) | {"id": row_id(self.next_id)})
            self.next_id += 1
        return self.if_they_fit(tables, rows | {table: [*rows[table], *more]}, rows)

    @staticmethod
    def if_they_fit(tables, new, old):
        try:
            Database().open(Case(tables, new, (), {}).schema, new)
            return new
        except Refused:
            return old

    def ask(self, request):
        """What the reference says to a request, and the rows it leaves. Nothing is kept."""
        before, self.by_rows = self.db.state, False
        try:
            self.db.ask(said(request), used(request, self.params))
            return None, self.db.dump(), self.db.state
        except Refused as error:
            self.by_rows = by_rows(error.code, error.misfits)
            return error.code, None, None
        except Exception:       # The checks run it again, and say so.
            return "broke", None, None
        finally:
            self.db.state = before

    def requested(self):
        """One request, the kinds of its changes, which one got it refused, and the code."""
        plans = [self.clash_on_the_way] * 5 + [self.checks_in_turn] + [self.nothing_left] * 2 + [self.checks_read_later] + [self.dropped_too_early] * 4 + [self.not_allowed_yet] * 5
        made = self.chance(0.2) and self.pick(plans)()
        if made:
            return made
        request, kinds, culprit, code, state = (), (), None, None, None
        start = self.shape, self.rows
        way_out, self.next, self.trouble = None, [], None
        self.piling = bool(self.model) and self.chance(0.12)
        if self.piling:
            self.trouble = self.pick(["does_not_fit", "does_not_fit", "does_not_fit", "unique_clash", "check_failed"])
            self.last = self.easy_to_spoil(), None
        turns = self.pick([4, 5, 6, 7] if self.piling else [1, 1, 2, 2, 3, 4, 5])
        while turns > 0 or self.next:
            turns -= 1
            planned, way_out = way_out or self.next and self.next.pop(0), None      # Each is only tried once, so this ends.
            new, kind = (planned, kind_of(planned, self.shape)) if planned else self.statement()
            if new is None:
                continue
            together = self.chance(0.6)
            tried = together and join(request, new) or (*request, new)
            found, rows, after = self.ask(tried)
            if kind and not (found or planned or self.next or self.simple or self.piling) and self.chance(0.01 + 0.4 / (1 + self.spoilt[kind]) ** 1.5):
                self.spoilt[kind] += 1      # It works, so a wrong name is the only thing wrong with it.
                new = self.wrong_name(new)
                tried = together and join(request, new) or (*request, new)
                found, rows, after = self.ask(tried)
            if self.piling and (not kind or found and not self.by_rows):
                continue
            if not kind and found and (code or self.chance(0.8 if found in STATIC else 0.5)):
                continue
            request, kinds, state = tried, (*kinds, kind) if kind else kinds, after
            culprit, code = (None if found is None else culprit if found == code else kind), found
            if found and not self.by_rows:
                break
            if kind:
                self.shape = self.shape.after(new)
                self.model = self.shape.tables
            what = new.edits[0].what if isinstance(new, s.Alter) else ""
            self.retyped = what in ("type", "add column") or self.retyped and what.startswith("rename")
            self.last = self.touched(new) or self.last
            self.rows, self.trouble = self.rows_after(rows), self.trouble if self.piling else found
            way_out = found and kind and kind == culprit and self.chance(0.4) and self.undo(new) or None
            if found and not way_out and not self.piling and self.chance(0.5):      # Otherwise it can have two things wrong with its rows.
                break
        if code is None and self.model and self.chance(0.4):
            new = self.sorted_by_last() or self.select()
            found, rows, after = self.ask((*request, new))
            if found is None:
                request, state = (*request, new), after
        if code is None and state:
            self.db.state = state
        else:
            self.shape, self.rows = start
            self.model = self.shape.tables
            self.known = self.rows_by_table()
        return (request, kinds, culprit, code) if request else self.requested()

    def clash_on_the_way(self):
        """A request with two rows that clash for a while, a new type before that's put right, and maybe another rule. A type that
        leaves the rows as they are lets the unique rule wait, and any other looks at it straight away. So does a link that stops
        going both ways, which sometimes stands in for the new type. None if nothing suits it."""
        def gentle(table, word):
            """Whether a field can get another type that doesn't write its rows again."""
            kind, details = table.fields[word]
            return kind == "enum" and word not in table.enums or kind == "row" and len(details) > 1

        def full(table, names):
            return [row for row in self.rows.get(table.name, ()) if all(row[w] is not None for w in names)]

        def suits(table, names):
            """Whether the rows would let a table have a new unique rule, and there are some for it to look at."""
            keys = [json.dumps([row[w] for w in names]) for row in full(table, names)]
            return 0 < len(set(keys)) == len(keys) and not any(set(names) == set(old) for old in table.uniques)
        found = [(x, names) for x in self.model.values() for names in x.uniques if full(x, names)]
        for x in self.model.values():
            able = [w for w, k in x.fields.items() if k[0] != "json"]
            found += [(x, names) for w in able if x.fields[w][0] in TYPE_CHANGES for names in ((w,), (w, self.pick(able))) if len(set(names)) == len(names) and suits(x, names)]
        best = [(x, names) for x, names in found if any(gentle(x, w) for w in names)]
        pairs = [(x, names) for x, names in found if x.ends and x.ends[2] and set(x.ends[:2]) <= set(names)]
        pairs += [(x, x.ends[:2]) for x in self.model.values() if x.ends and x.ends[2] and suits(x, x.ends[:2])]
        if not found and not pairs:
            return None
        table, names = self.pick(pairs if pairs and self.chance(0.6) else best if best and self.chance(0.75) else found or pairs)
        soft, params = [w for w in names if gentle(table, w)], dict(self.params)
        word = self.pick(soft if soft and self.chance(0.8) else names if self.chance(0.8) else table.fields)
        if table.ends and table.ends[2] and set(table.ends[:2]) <= set(names) and self.chance(0.6):
            change = self.edit(table, "drop ends", value=t.NewEnds(*table.ends, None, 0, 0))
        else:
            change = self.same_values(table, word) if gentle(table, word) and self.chance(0.5) else self.new_type(table, word)
        self.last, self.stay = (table.name, word), True
        extra = self.chance(0.3) and self.pick([self.make_add_unique, self.make_add_check])()
        self.stay = False
        rule = [self.edit(table, "add unique", names=names)] if names not in table.uniques else []
        spoil, tidy = self.clash_and_back(table, names, self.pick(full(table, names)), change)
        found = change and self.whole((*rule, spoil, *filter(None, self.pick([(change, extra), (extra, change)]))), (tidy,))
        self.params = self.params if found else params
        return found

    def checks_in_turn(self):
        """A new type for a field in one table, then a check that another table's rows break, then one that this table's rows break.
        Which of the two it's about depends on whether the new type asked any checks again. None if there aren't two tables."""
        tables = [x for x in self.model.values() if self.rows.get(x.name)]
        if len(tables) < 2:
            return None
        table = self.pick([x for x in tables if x.checks] or tables)
        words = [w for w in table.fields if self.checked(table, w)]
        change = self.new_type(table, self.pick(words if words and self.chance(0.6) else table.fields))

        def broken(table):
            for _ in range(8):
                rule = self.rule(table)
                new = rule and self.edit(table, "add check", value=rule)
                if new and self.ask((new,))[0] and self.by_rows:
                    return new
        checks = broken(self.pick([x for x in tables if x is not table])), broken(table)
        return self.whole((change, *checks)) if change and all(checks) else None

    def checks_read_later(self):
        """A list with a check that makes no sense on the way. It names a field that comes later, or compares two numbers that both
        become floats. Sometimes the part that puts it right is missing."""
        table = self.table()
        if not table:
            return None
        numbers = [w for w, k in table.fields.items() if k[0] == "int"]
        if len(numbers) > 1 and self.chance(0.5):
            a, b = self.rng.sample(numbers, 2)
            rule = t.Compare(0, 0, self.pick(["<", "!=", ">="]), name(a), name(b))
            there = any(bare(rule) == bare(check) for check in table.checks)
            steps = [self.edit(table, "type", name=w, value=self.new_field(w, "float", ())) for w in (a, b)]
            steps = [*([] if there else [self.edit(table, "add check", value=rule)]), *steps]
        else:
            word = self.new_field_name(table)
            f = replace(self.scalar_field(word), optional=True, unique=False)
            kind = Shape().kind(table, f)
            rule = self.edit(table, "add check", value=self.simple_rule(word, kind))
            back = self.edit(table, "drop check", value=rule.edits[0].value)
            steps = [rule, self.pick([back, *[self.edit(table, "add column", value=f)] * 3])]
        return self.whole(steps[:-1] if self.chance(0.2) else steps, codes=("unknown_field", "type_mismatch"))

    def dropped_too_early(self):
        """A list that drops a table or a type before the fields that use it, or points at a table that isn't there yet. Then it mostly
        puts that right, one field at a time. None if nothing suits it."""
        what, codes = self.pick(["table", "table", "type", "missing"]), ("table_in_use", "type_in_use", "unknown_table")
        if what == "missing":
            missing = self.new_word(TABLES, self.names(), sure=True)
            if missing in self.names():
                return None
            f = self.new_field("owner", "references", tuple((x, 0) for x in self.pick([[missing], [missing, *self.model][:2]])), self.chance(0.8),
                               inverse=self.new_way(sure=True) if self.chance(0.5) else None)       # The table is enough of a mistake.
            table, other = self.table(lambda x: "owner" not in {*x.fields, *x.ways}), t.Create(0, 0, missing, 0, (self.scalar_field("size"),), (), (), (), ())
            if table and self.chance(0.5):
                step, gone = self.edit(table, "add column", value=f), self.edit(table, "drop column", name="owner", sure=self.chance(0.7))
            else:
                word = self.new_word(TABLES, {*self.names(), missing}, sure=True)
                step = replace(other, table=word, fields=(self.scalar_field("size"), f))
                gone = self.pick([s.DropTable(0, 0, word, 0, False), s.Alter(0, 0, word, 0, (s.Edit(0, 0, "drop column", name="owner"),))])
            # Only a new table can take the name, and one has to, even if the reference has gone again.
            taken, away = s.CreateType(0, 0, missing, 0, (("a", 0), ("b", 0))), s.DropTable(0, 0, missing, 0, False)
            there = self.table()
            named = s.Alter(0, 0, there.name if there else step.table, 0, (s.Edit(0, 0, "rename to", to=missing),))
            now = s.Alter(0, 0, missing, 0, (s.Edit(0, 0, "rename to", to=self.new_word(TABLES, {*self.names(), missing, "Thing"})),))
            return self.whole(self.pick([(step,), (step, gone), *[(step, other)] * 3, *[(step, gone, other)] * 2, (step, other, away), (step, other, now, named), (step, named, other),
                                         (step, taken), (taken, step), (taken, step, s.DropType(0, 0, missing, 0), other)]), codes=(*codes, "duplicate_name"))
        if what == "table":
            table = self.table(self.referenced)
            users = [(x, w) for x in self.model.values() if table and x is not table for w, k in x.fields.items() if k[0] == "row" and table.name in k[1]]
            steps = table and [s.DropTable(0, 0, table.name, 0, self.chance(0.9))]
        else:
            word = self.pick([name for x in self.model.values() for name in x.enums.values()] or [None])
            users = [(x, w) for x in self.model.values() for w, name in x.enums.items() if name == word]
            steps = word and [s.DropType(0, 0, word, 0)]
        if not steps:
            return None
        gone = set()
        for user, word in self.rng.sample(users, len(users)):
            if user.name in gone or self.chance(0.1):
                continue
            kind, details = user.fields[word]
            if kind == "row":
                left = [x for x in self.model if x != table.name and x not in gone and (x in details or self.chance(0.2))]
                new = ("references", tuple((x, 0) for x in left)) if left else None
            else:
                new = "enum", tuple((c, 0) for c in (details if self.chance(0.5) else self.rng.sample(details, len(details) - (len(details) > 1 and self.chance(0.4)))))
            way = self.pick(["type", "type", "type", "drop column", "drop column", "drop table"])
            if way == "type" and new:
                steps.append(self.edit(user, "type", name=word, value=self.new_field(word, *new)))
            elif way == "drop table" and not self.referenced(user):
                gone.add(user.name)
                steps.append(s.DropTable(0, 0, user.name, 0, self.chance(0.9)))
            else:
                steps.append(self.edit(user, "drop column", name=word, sure=self.chance(0.9)))
        if self.chance(0.1):       # Another one with the same name doesn't put it right.
            back = self.pick([s.CreateType(0, 0, steps[0].type, 0, (("a", 0), ("b", 0)))] if what == "type" else
                             [t.Create(0, 0, table.name, 0, (self.scalar_field("size"),), (), (), (), ())])
            steps.insert(self.rng.randint(1, len(steps)), back)
        return self.whole(steps, codes=codes)

    def not_allowed_yet(self):
        """A list that leaves a structure nobody could make in one go, and then mostly puts it right. None if nothing suits it."""
        plans = [self.loose_end, self.cleared_but_required, self.rule_twice, self.rule_on_json, self.way_back_twice, self.rule_on_one_end,
                 self.two_kinds_of_end]
        steps = self.pick(plans)()
        if not steps:
            return None
        *first, last = filter(None, steps)
        return self.whole((*first, *([] if self.chance(0.15) else [last])), codes=("bad_ends", "one_end_unique", "bad_rule", "end_inverse", "bad_field_option", "duplicate_name"))

    def loose_end(self):
        table = self.table(lambda x: x.ends)
        word = table and self.pick(table.ends[:2])
        return table and [self.edit(table, "set optional", name=word), self.edit(table, "drop optional", name=word)]

    def cleared_but_required(self):
        """A delete can only clear a field that's optional."""
        table, word = self.field("row", fits=lambda x, w: w not in (x.ends or ()))
        if not table:
            return None
        clear, keep = (self.edit(table, "set on delete", name=word, to=to) for to in ("set null", "restrict"))
        if word in table.optional:
            return clear, self.edit(table, "drop optional", name=word), self.pick([keep, self.edit(table, "set optional", name=word)])
        return clear, self.pick([keep, self.edit(table, "set optional", name=word)])

    def rule_twice(self):
        """The same rule or index, perhaps with its fields the other way round. Then one of the two goes."""
        table = self.table(lambda x: x.uniques or x.checks or x.indexes)
        if not table:
            return None
        what, rule = self.pick([*(("unique", x) for x in table.uniques), *(("check", x) for x in table.checks), *(("index", x) for x in table.indexes)])
        if what == "index":
            return t.CreateIndex(0, 0, None, 0, table.name, 0, *rule[1:]), s.DropIndex(0, 0, None, table.name, *rule[1:])
        if what == "check":
            add = self.edit(table, "add check", name=self.new_rule(table), value=rule)
            return add, self.edit(table, "drop check", value=rule)
        add = self.edit(table, "add unique", name=self.new_rule(table), names=self.pick([rule, rule[::-1]]))
        name = add.edits[0].name if self.chance(0.5) else ""
        return add, self.edit(table, "drop constraint", name=name) if name else self.edit(table, "drop unique", names=rule)

    def rule_on_json(self):
        table, word = self.field("json")
        return table and [self.edit(table, "add unique", names=(word,)), self.edit(table, "drop unique", names=(word,))]

    def way_back_twice(self):
        """One reference takes the name of another one's way back, and then one of them gives it up. Or it's a field and a way back."""
        ways = [(x, w, k[1]) for x in self.model.values() for w, k in x.fields.items() if k[0] == "row" and w in x.back]
        others = [(a, b) for a in ways for b in ways if a[:2] != b[:2] and set(a[2]) & set(b[2])]
        if ways and (not others or self.chance(0.4)):
            table, word, targets = self.pick(ways)
            back = self.edit(table, "drop inverse", name=word)
            target = self.model.get(self.pick(targets))
            field = target and self.pick(target.fields)
            if self.chance(0.5):
                return target and [self.edit(target, "add column", value=replace(self.scalar_field(table.back[word]), optional=True)), back]
            return target and [self.edit(table, "set inverse", name=word, to=field), self.pick([back, self.edit(target, "drop column", name=field, sure=True)])]
        if not others:
            return None
        (table, word, _), (other, also, _) = self.pick(others)
        way_out = self.pick([self.edit(other, "drop inverse", name=also), self.edit(other, "set inverse", name=also, to=self.new_way()),
                             self.edit(table, "drop inverse", name=word)])
        return self.edit(table, "set inverse", name=word, to=other.back[also]), way_out

    def rule_on_one_end(self):
        """A link that goes both ways can't have one, and neither can one of its ends have a way back."""
        table = self.table(lambda x: x.ends and x.ends[2])
        if not table:
            return None
        a, b, _ = table.ends
        names = self.pick([(a,), (b,), *((w, a) for w, k in table.fields.items() if w not in (a, b) and k[0] != "json")])
        apart = self.edit(table, "drop ends", value=t.NewEnds(b, a, True, None, 0, 0))
        if self.chance(0.4):
            return self.edit(table, "set inverse", name=a, to=self.new_way()), self.pick([apart, self.edit(table, "drop inverse", name=a)])
        return self.edit(table, "add unique", names=names), self.pick([apart, self.edit(table, "drop unique", names=names)])

    def two_kinds_of_end(self):
        """The ends of a link that goes both ways point at one table, so both have to move before it's right again."""
        table, other = self.table(lambda x: x.ends and x.ends[2]), self.table()
        return table and [self.edit(table, "type", name=w, value=self.new_field(w, "references", ((other.name, 0),))) for w in table.ends[:2]]

    def nothing_left(self):
        """A list that takes a table's last field or an enum's last choice, and then mostly puts something right: a new one, or the
        table or type goes too. None if nothing suits it."""
        what, table = self.pick(["table", "type", "field"]), self.table()
        if not table:
            return None
        if what == "table":
            word, steps = table.name, self.empty(table)
            ends = [self.edit(table, "add column", value=replace(self.scalar_field(self.new_field_name(table)), optional=self.chance(0.7))),
                    s.DropTable(0, 0, word, 0, self.chance(0.8))]
        elif what == "type":
            word = self.pick([*self.shape.types, "Mood"])
            make = [] if word in self.shape.types else [s.CreateType(0, 0, word, 0, (("a", 0), ("b", 0))[:self.pick([1, 2])])]
            choices = self.shape.types.get(word) or [c for c, _ in make[0].choices]
            steps = [*make, *(s.AlterType(0, 0, word, 0, s.Edit(0, 0, "drop value", choice=c)) for c in self.rng.sample(choices, len(choices)))]
            ends = [s.AlterType(0, 0, word, 0, s.Edit(0, 0, "add value", to="new")), s.DropType(0, 0, word, 0)]
        else:
            table, word = self.field("enum", fits=lambda x, w: w not in x.enums)
            if not table:
                return None
            choices = table.fields[word][1]
            steps = [self.edit(table, "drop value", name=word, choice=c) for c in self.rng.sample(choices, len(choices))]
            ends = [self.edit(table, "add value", name=word, to="new"), self.edit(table, "drop column", name=word, sure=True)]
        end = () if self.chance(0.15) else (self.pick(ends),)
        between = (self.select(),) if end and self.chance(0.1) else ()
        return self.whole((*steps, *between, *end), codes=("bad_rule",))

    def empty(self, table):
        """Changes that drop all of a table's fields, and whatever holds on to them first."""
        steps = [self.edit(table, "drop check", value=check) for check in table.checks] + [self.edit(table, "drop unique", names=names) for names in table.uniques]
        steps += [s.DropIndex(0, 0, None, table.name, fields, down) for _, fields, down in table.indexes]
        steps += [self.edit(table, "drop named by", name=table.named_by)] if table.named_by else []
        steps += [self.edit(table, "drop ends", value=t.NewEnds(*table.ends, None, 0, 0))] if table.ends else []
        sure = self.chance(0.9)
        return [*steps, *(self.edit(table, "drop column", name=w, sure=sure) for w in self.rng.sample(list(table.fields), len(table.fields)))]

    def new_type(self, table, word):
        """A change of type for one field, or None if the one it picks doesn't suit it."""
        self.last, self.stay = (table.name, word), True
        new = getattr(self, "make_" + self.pick(TYPE_CHANGES.get(table.fields[word][0], ("a type to itself",))).replace(" ", "_"))()
        self.stay = False
        return new

    def whole(self, statements, tidy=(), codes=()):
        """Asks a request in one go, because it wouldn't work part of the way. `tidy` puts its rows right at the end. Gives what
        `requested` does, or None if it's refused for something besides the rows or these codes. Other requests do that."""
        code, rows, after = self.ask((*statements, *tidy))
        if code and not self.by_rows and code not in codes:
            return None
        request, kinds, shape, culprit = (), [], self.shape, None
        for i, tree in enumerate(statements):
            request = is_change(tree) and self.chance(0.5) and join(request, tree) or (*request, tree)
            if is_change(tree):
                kinds.append(kind_of(tree, shape))
                shape = shape.after(tree)
                if code and not culprit and self.ask((*statements[:i + 1], *tidy))[0] == code:
                    culprit = kinds[-1]
        if not code:
            self.db.state, self.shape, self.model, self.rows = after, shape, shape.tables, rows
            self.known = self.rows_by_table()
        return (*request, *tidy), tuple(kinds), culprit, code

    def same_values(self, table, word):
        """Another type for a field that every row is already right for: more choices at the end, or other tables besides the ones
        it can point at."""
        kind, old = table.fields[word]
        if kind == "enum":
            new = [*old, *(c for c in ("new", "late") if c not in old and self.chance(0.7))]
        else:
            new = self.rng.sample(among := [*old, *(x for x in self.model if x not in old and self.chance(0.5))], len(among))
        return self.edit(table, "type", name=word, value=self.new_field(word, "enum" if kind == "enum" else "references", tuple((x, 0) for x in new)))

    def clash_and_back(self, table, names, row, change):
        """Two statements. One makes another row the same as this one as far as a unique rule goes, and the other undoes it."""
        def about(id):
            return t.Compare(0, 0, "=", name("id"), lit("text", id))
        others = [x for x in self.rows[table.name] if x["id"] != row["id"]]
        if not others or not self.free or self.chance(0.3):
            id = row_id(self.free.pop()) if self.free else row_id(999)
            copy = t.Insert(0, 0, table.name, 0, (("id", 0, lit("text", id)), *((w, 0, self.as_saved(table, row, w)) for w in table.fields)))
            return copy, t.Delete(0, 0, table.name, 0, False, about(id))
        other = self.pick(others)
        there = {w: self.as_saved(table, other, w) for w in names}
        added = [c for c, _ in change.edits[0].value.details if c == "new"] if change and change.edits[0].what == "type" and change.edits[0].value.type == "enum" else []
        if added and change.edits[0].name in names and self.chance(0.6):       # A choice that's only there after the change.
            there[change.edits[0].name] = lit("text", "new")
        spoil = t.Update(0, 0, table.name, 0, False, tuple((w, 0, self.as_saved(table, row, w)) for w in names), about(other["id"]))
        if self.chance(0.2):
            return spoil, t.Delete(0, 0, table.name, 0, False, about(other["id"]))
        return spoil, t.Update(0, 0, table.name, 0, False, tuple((w, 0, v) for w, v in there.items()), about(other["id"]))

    def easy_to_spoil(self):
        """The table with the most values that a change of structure could take away."""
        def count(table):
            return sum(row.get(w) is None or k[0] == "enum" or k[0] == "row" and len(k[1]) > 1
                       for row in self.rows.get(table.name, ()) for w, k in table.fields.items())
        return max(self.model.values(), key=count).name

    def rows_by_table(self):
        return {table.made: (dict(table.fields), self.rows[name]) for name, table in self.model.items()}

    def rows_after(self, rows):
        """The rows a request leaves. A refused one leaves none to look at, so these are the last ones, for each table with the
        same fields."""
        if rows is not None:
            self.rows = rows
            self.known = self.rows_by_table()
            return rows
        before = {name: self.known.get(table.made, ({}, ())) for name, table in self.model.items()}
        return {name: found if fields == self.model[name].fields else [] for name, (fields, found) in before.items()}

    @staticmethod
    def touched(atom):
        """The table and field a statement leaves behind, by the names they have after it. No field means any of them."""
        if isinstance(atom, (t.Insert, t.Update)):
            return atom.table, None
        if not isinstance(atom, s.Alter):
            return None
        e = atom.edits[0]
        if e.what == "rename to":
            return e.to, None
        if e.what in ("rename column", "add column"):
            return atom.table, e.to or e.value.name
        if e.what in ("add ends", "drop ends"):
            return atom.table, e.value.a
        found = [x.name for x in nodes(e.value) if isinstance(x, t.Name)] if e.what in ("add check", "drop check") else [e.name, *e.names]
        return atom.table, next(filter(None, found), None) if e.what != "drop column" else None

    def sorted_by_last(self):
        """Sometimes, the field that changed last, in order. For an enum that's most of the time, because nothing else shows
        where its choices go."""
        table, word = self.last or (None, None)
        kind = self.model[table].fields.get(word, ("",))[0] if table in self.model else ""
        if kind not in generate.ORDERED or not self.chance(0.8 if kind == "enum" else 0.2):
            return None
        return t.Select(0, 0, False, (t.Column(name(word), word, 0),), t.Source(0, 0, "table", table, 0), None, 0, None, (), None,
                        ((name(word), self.chance(0.3)),), None, None)

    def statement(self):
        """A statement, and the kind of change it is if it's one."""
        if not self.model or self.chance(0.75):
            return self.change_of_structure()
        return (self.select() if self.chance(0.15) else self.change()), None

    def change_of_structure(self):
        """The kinds that have turned up least come up most, so none is left out. Some mistakes only show when two changes meet
        in one field, so the next one often stays with the last."""
        kinds, self.stay = list(KINDS), self.last is not None and self.last[0] in self.model and self.chance(0.3)
        first = ()
        if self.trouble in MORE_OF and self.last and self.last[0] in self.model and self.chance(0.85 if self.piling else 0.7):
            # Values that don't fit go by table first, so another table would only hide which change it was.
            self.last, self.stay, first = (self.last[0], None), self.trouble == "does_not_fit", MORE_OF[self.trouble]
        elif self.stay and self.retyped and self.chance(0.6):
            first = TYPE_CHANGES.get(self.model[self.last[0]].fields.get(self.last[1], ("",))[0], ("a type to itself",))
        while kinds:
            kind = self.pick(first) if first else self.rng.choices(kinds, [1 / (4 + self.done[k]) for k in kinds])[0]
            first = ()
            kinds.remove(kind)
            new = getattr(self, "make_" + kind.replace(" ", "_"))()
            if new is not None and (not self.stay or self.about_last(new)):
                self.stay = False
                kind = kind_of(new, self.shape)     # It might take another change first.
                self.done[kind] += 1
                return new, kind
        self.stay = False
        return None, None

    def about_last(self, atom):
        if isinstance(atom, s.AlterType):
            return atom.type in self.last_types()
        return not isinstance(atom, t.Create) and getattr(atom, "table", None) == self.last[0]

    def last_types(self):
        """The enum types with a name that the last field uses, or any field of its table."""
        table, word = self.last
        return [x for w, x in self.model[table].enums.items() if word in (None, w)]

    def undo(self, atom):
        """What takes back a change the rows don't suit. A list is judged where it ends, so it works again."""
        if not isinstance(atom, s.Alter) or atom.table not in self.model:
            return None
        e, table = atom.edits[0], self.model[atom.table]
        match e.what:
            case "add unique":
                return self.edit(table, "drop unique", names=e.names)
            case "add check":
                return self.edit(table, "drop check", value=e.value)
            case "drop optional":
                return self.edit(table, "set optional", name=e.name)
            case "type" if (back := self.lost_tables(table, e.name)) and self.chance(0.7):
                stay = [x for x in table.fields[e.name][1] if self.chance(0.7)]
                return self.edit(table, "type", name=e.name, value=self.new_field(e.name, "references", tuple((x, 0) for x in self.rng.sample([*stay, *back], len(stay) + len(back)))))
            case "add column" if not e.value.checks and not e.value.unique and not e.value.default and self.chance(0.5):
                return self.edit(table, "set optional", name=e.value.name)
            case "add column" | "type" | "drop value" if len(table.fields) > 1 and self.unused(table, e.name or e.value.name):
                return self.edit(table, "drop column", name=e.name or e.value.name, sure=self.chance(0.9))
        return None

    def lost_tables(self, table, word):
        """The tables a reference to several could point at when the list began and can't now. They can still come back."""
        before, now = self.known.get(table.made, ({}, ()))[0].get(word, ("", ())), table.fields[word]
        if before[0] != "row" or min(len(before[1]), len(now[1])) < 2:
            return []
        return [x for x in before[1] if x in self.model and x not in now[1]]

    def wrong_name(self, atom):
        """The same change with one name wrong."""
        if isinstance(atom, s.Alter):
            e = atom.edits[0]
            if e.name and self.chance(0.6):
                wrong = self.pick(["nothing", "id"])
                return replace(atom, edits=(replace(e, name=wrong, value=replace(e.value, name=wrong) if e.what == "type" else e.value),))
            if e.names:
                return replace(atom, edits=(replace(e, names=("nothing", *e.names[1:])),))
        if isinstance(atom, (s.AlterType, s.DropType)):
            return replace(atom, type="Nothing")
        if isinstance(atom, s.CreateType):
            return replace(atom, choices=atom.choices * 2)
        if isinstance(atom, s.DropIndex) and atom.name:
            return replace(atom, name="nothing")
        return replace(atom, table="Nothing" if not isinstance(atom, t.Create) else self.pick(self.model or ["select"]))

    # Statements about rows

    def change(self):
        new = super().change()
        if not isinstance(new, t.Insert):
            return new
        id = row_id(self.free.pop()) if self.free and self.chance(0.95) else new.sets[0][2].value
        rows = self.rows.get(new.table)
        sets = self.like(self.model[new.table], self.pick(rows), new.sets[1:]) if rows and self.chance(0.45) else new.sets[1:]
        return replace(new, sets=(("id", 0, lit("text", id)), *sets))

    def like(self, table, row, others):
        """The values of a row that's there, so a unique rule has something to find. Two links are sometimes the other way round,
        one value sometimes comes from `others`, and a field with a default is often left to it."""
        row, ends = dict(row), [w for w, k in table.fields.items() if k[0] == "row" and len(k[1]) == 1]
        if len(ends) > 1 and table.fields[ends[0]] == table.fields[ends[1]] and self.chance(0.5):
            row[ends[0]], row[ends[1]] = row[ends[1]], row[ends[0]]
        other = {self.pick([w for w, *_ in others])} if others and self.chance(0.4) else ()
        return (*(x for x in others if x[0] in other), *((w, 0, self.as_saved(table, row, w)) for w in table.fields
                  if w not in other and not (w in table.defaults and self.chance(0.6))))

    def as_saved(self, table, row, word):
        """A row's value for a field, as something a request can say."""
        v, kind = row[word], table.fields[word]
        if v is None:
            return lit("null", None)
        if kind[0] == "row" and len(kind[1]) == 1:
            v = {"table": kind[1][0], "id": v}
        return self.param(json.dumps(v) if kind[0] == "json" else v)

    # Parts of a change

    def edit(self, table, what, **more):
        return s.Alter(0, 0, table.name, 0, (s.Edit(0, 0, what, **more),))

    def table(self, fits=lambda table: True):
        """A table that something can be done to. One with rows comes up more."""
        found = [x for x in self.model.values() if fits(x)]
        if self.stay:
            return next((x for x in found if x.name == self.last[0]), None)
        return self.pick([x for x in found if self.rows.get(x.name)] or found) if found and self.chance(0.8) else self.pick(found) if found else None

    def field(self, *kinds, fits=lambda table, name: True):
        """A field, as its table and its name. None if there's none that fits."""
        found = [(x, w) for x in self.model.values() for w, k in x.fields.items() if (not kinds or k[0] in kinds) and fits(x, w)]
        if self.stay:
            again = [(x, w) for x, w in found if x.name == self.last[0] and self.last[1] in (None, w)]
            return self.pick(again) if again else (None, None)
        full = [(x, w) for x, w in found if self.rows.get(x.name)]
        return self.pick(full if full and self.chance(0.8) else found) if found else (None, None)

    def edit_some(self, what, *kinds, fits=lambda table, name: True, **more):
        table, word = self.field(*kinds, fits=fits)
        return table and self.edit(table, what, name=word, **more)

    def new_word(self, words, taken, sure=False):
        """A name. It's free if one is and `sure` says so, and otherwise nearly always."""
        free = [w for w in words if w not in taken]
        return self.pick(free) if free and (sure or self.chance(0.96)) else self.pick(sorted(taken) or words)       # A set has no order of its own, and a seed has to repeat.

    def names(self):
        """The names of the tables and enum types there are. They can't share one."""
        return {**self.model, **self.shape.types}

    def new_field_name(self, table):
        return self.new_word(FIELDS, {*table.fields, *table.ways})

    def new_way(self, sure=False):
        return self.new_word(WAYS, {w for x in self.model.values() for w in (*x.fields, *x.ways)}, sure)

    def new_rule(self, table):
        return self.new_word(("first", "second", "third"), table.names) if self.chance(0.5) else ""

    def unused(self, table, word):
        """Whether nothing stops a field from going."""
        return not (any(word in names for names in table.uniques) or any(word in fields for _, fields, _ in table.indexes)
                    or word in (*(table.ends or ())[:2], table.named_by) or self.checked(table, word))

    def checked(self, table, word):
        return any(x == name(word) for check in table.checks for x in nodes(check))

    def default(self, kind):
        word, details = kind
        return self.starting_value(word, tuple((c, 0) for c in details) if word == "enum" else (str(details), 0) if word == "decimal" else ())

    def referenced(self, table):
        return any(table.name in k[1] for x in self.model.values() if x is not table for k in x.fields.values() if k[0] == "row")

    def rule(self, table, word=None):
        """A check on a table, or on one field. Its rows often pass it."""
        fields = {w: k for w, k in table.fields.items() if (w == word if word else k[0] not in ("json", "row"))}
        if not fields:
            return None
        word = self.pick(fields)
        kind = fields[word]
        numbers = [w for w, k in table.fields.items() if k[0] in ("int", "decimal")]
        alike = [w for w, k in table.fields.items() if w != word and k == kind]
        roll = self.rng.random()
        if kind[0] in ("int", "decimal") and roll < 0.3:
            signs = "+-*" if self.simple else "+-*//"        # Postgres rounds a division, and Hemolith refuses to.
            other = name(self.pick(numbers)) if self.simple or self.chance(0.6) else lit("number", self.pick("0379"))
            made = t.Arithmetic(0, 0, name(word), ((self.pick(signs), other),))
            return t.Compare(0, 0, self.pick(["<", ">", "!=", ">="]), made, lit("number", self.pick(["0", "1", "-3", "10"])))
        if roll < 0.4:
            return t.Logic(0, 0, self.pick(["and", "or"]), (t.IsNull(0, 0, name(word), self.chance(0.5)), self.simple_rule(word, kind)))
        if roll < 0.45:
            return t.Not(0, 0, self.simple_rule(word, kind))
        if alike and roll < 0.65:
            return t.Compare(0, 0, self.pick(["<", "<=", "!=", "="]), name(word), name(self.pick(alike)))
        return self.simple_rule(word, kind)

    def simple_rule(self, word, kind):
        if kind[0] in ("json", "row"):
            return t.IsNull(0, 0, name(word), self.chance(0.5))
        return t.Compare(0, 0, self.pick(["!=", "!=", ">=", ">=", "<", "="]), name(word), self.default(kind))

    # One function for each kind in KINDS. None means nothing here suits it.

    def make_create_table(self):
        word = self.new_word(TABLES, self.names())
        fields = [self.scalar_field(w) for w in self.rng.sample(FIELDS, self.pick([1, 2, 3]))]
        if self.chance(0.6):
            targets = self.rng.sample([*self.model, word], self.pick([1, 1, 2]) if self.model else 1)
            fields.append(self.new_field("owner", "references", tuple((x, 0) for x in dict.fromkeys(targets)), optional=word in targets or self.chance(0.5),
                                         inverse=self.new_way() if self.chance(0.5) else None))
        named = ((self.pick(fields).name, 0),) if self.chance(0.2) else ()
        return t.Create(0, 0, word, 0, tuple(fields), (), (), (), named)

    def make_drop_table(self):
        table = self.table(lambda x: not self.referenced(x)) if self.chance(0.7) else self.table()
        return table and s.DropTable(0, 0, table.name, 0, self.chance(0.75))

    def make_rename_to(self):
        table = self.table()
        return table and self.edit(table, "rename to", to=table.name if self.chance(0.05) else self.new_word(TABLES, self.names()))

    def make_add_column(self):
        # A new field without a value is fine in a table with no rows.
        table = (self.chance(0.15) and self.table(lambda x: not self.rows.get(x.name))) or self.table()
        if not table:
            return None
        word = self.new_field_name(table)
        if self.chance(0.25):
            targets = self.rng.sample(list(self.model), min(len(self.model), self.pick([1, 1, 2])))
            loose = self.chance(0.8)
            f = self.new_field(word, "references", tuple((x, 0) for x in targets), loose, inverse=self.new_way() if self.chance(0.5) else None,
                               on_delete=self.pick(["cascade", "restrict", None, *(["set null"] if loose else [])]))
        else:
            f = replace(self.scalar_field(word), unique=self.chance(0.12))
            kind = Shape().kind(table, f)
            if not f.default and not f.optional and self.chance(0.7 if self.rows.get(table.name) else 0.2):
                f = replace(f, default=self.default(kind))
            if self.chance(0.25) and kind[0] != "json":
                f = replace(f, checks=((self.simple_rule(word, kind), 0),))
            if f.type == "enum" and self.shape.types and self.chance(0.4):
                f = self.of_a_type(f)
        return self.edit(table, "add column", value=f)

    def of_a_type(self, f):
        """The same field with one of the enum types that have a name."""
        word = self.pick(self.shape.types)
        default = f.default and lit("text", self.pick(self.shape.types[word]))
        return replace(f, type="named", details=((word, 0),), default=default, checks=())

    def make_drop_column(self):
        easy = self.chance(0.8)
        table, word = self.field(fits=lambda x, w: not easy or len(x.fields) > 1 and self.unused(x, w))
        return table and self.edit(table, "drop column", name=word, sure=self.chance(0.75))

    def make_rename_column(self):
        easy = self.chance(0.85)
        table, word = self.field(fits=lambda x, w: not easy or not self.checked(x, w))
        return table and self.edit(table, "rename column", name=word, to=word if self.chance(0.05) else self.new_field_name(table))

    def huge(self, table, word):
        """Whether a field has a number near the limits, which is where a conversion can fail."""
        return any(row[word] is not None and abs(int(row[word])) >= 2**53 for row in self.rows.get(table.name, ()))

    def to_type(self, kind, make):
        """Gives a field another type. `make` gives the type's word and details."""
        easy, table = self.chance(0.9), None
        if kind == "int" and self.chance(0.5):
            table, word = self.field(kind, fits=self.huge)
        if table is None:
            table, word = self.field(kind, fits=lambda x, w: not easy or not self.checked(x, w) or self.chance(0.3))
        return table and self.edit(table, "type", name=word, value=self.new_field(word, *make(table, word)))

    def places(self, choices="0122346"):
        return "decimal", (self.pick([*choices, "11", "28"]), 0)

    def make_int_to_decimal(self):
        return self.to_type("int", lambda x, w: self.places("0369" if self.huge(x, w) else "0122346"))

    def make_int_to_float(self):
        return self.to_type("int", lambda x, w: ("float", ()))

    def make_decimal_to_int(self):
        return self.to_type("decimal", lambda x, w: ("int", ()))

    def make_decimal_to_decimal(self):
        return self.to_type("decimal", lambda x, w: ("decimal", (str(x.fields[w][1]), 0)) if self.chance(0.25) else self.places())

    def make_enum_to_enum(self):
        def choices(table, word):
            if self.shape.types and self.chance(0.3):
                return "named", ((self.pick(self.shape.types), 0),)
            old = list(table.fields[word][1])
            new = self.rng.sample(old, len(old) - (len(old) > 1 and self.chance(0.4)))
            if self.chance(0.4):        # In the order they had, nothing has to be written again.
                new.sort(key=old.index)
            new += ["new"] if self.chance(0.3) and "new" not in old else []
            if self.chance(0.12):       # None of the choices stay, so the rows have to be missing one.
                new = [c for c in ("late", "lost") if c not in old] or new
            return "enum", tuple((c, 0) for c in new)
        return self.to_type("enum", choices)

    def make_reference_to_reference(self):
        def targets(table, word):
            old = table.fields[word][1]
            new = [x for x in self.model if (x in old) != self.chance(0.3)] or [self.pick(self.model)]
            return "references", tuple((x, 0) for x in self.rng.sample(new, len(new)))
        return self.to_type("row", targets)

    def make_a_type_to_itself(self):
        kinds = ["int", "text", "float", "date", "json", "boolean", "bytes", "time", "timestamp"]
        kind = self.model[self.last[0]].fields.get(self.last[1], ("",))[0] if self.stay else ""
        return self.to_type(kind if kind in kinds else self.pick(kinds), lambda x, w: x.fields[w])

    def make_any_other_type(self):
        def other(table, word):
            old = table.fields[word][0]
            near = {"decimal": "float", "float": "int", "int": "text", "enum": "text", "row": "text", "text": "int"}.get(old)
            if near and self.chance(0.6):       # The ones that are easiest to let through.
                return near, ()
            return self.pick([k for k in ("int", "text", "float", "date", "json", "boolean") if k != old and (old, k) not in CONVERTS]), ()
        return self.to_type(self.pick(["int", "text", "float", "date", "json", "boolean", "decimal", "enum", "row"]), other)

    def make_set_default(self):
        table, word = self.field()
        if not table:
            return None
        kind = table.fields[word]
        easy = kind[0] != "row" and self.chance(0.92)
        return self.edit(table, "set default", name=word, value=self.default(kind) if easy else lit("text", "no such thing"))

    def make_drop_default(self):
        return self.edit_some("drop default", fits=lambda x, w: w in x.defaults or self.chance(0.1))

    def make_set_optional(self):
        return self.edit_some("set optional", fits=lambda x, w: w not in x.optional and (w not in (x.ends or ()) or self.chance(0.1)))

    def make_drop_optional(self):
        return self.edit_some("drop optional", fits=lambda x, w: w in x.optional or self.chance(0.1))

    def make_set_on_delete(self):
        return self.edit_some("set on delete", "row", to=self.pick(["cascade", "restrict", "set null"]))

    def make_set_inverse(self):
        return self.edit_some("set inverse", "row", to=self.new_way())

    def make_drop_inverse(self):
        return self.edit_some("drop inverse", "row", fits=lambda x, w: w in x.back or self.chance(0.2))

    def make_set_inverse_of_a_pair(self):
        table = self.table(lambda x: x.ends and (x.ends[2] or self.chance(0.1)))
        return table and self.edit(table, "set inverse", to=self.new_way())

    def make_drop_inverse_of_a_pair(self):
        table = self.table(lambda x: x.ends and (x.ends[2] or self.chance(0.1)))
        return table and self.edit(table, "drop inverse")

    def own_choice(self, what, **more):
        """A change to a field's own choices. `more` picks each part from the choices there are."""
        table, word = self.field("enum", fits=lambda x, w: w not in x.enums or self.chance(0.1))
        return table and self.edit(table, what, name=word, **{k: pick(table.fields[word][1]) for k, pick in more.items()})

    def new_choice(self, old):
        return self.new_word(("new", "lost", "it's", "a", "open"), old)

    def make_add_value(self):
        return self.own_choice("add value", to=self.new_choice)

    def make_rename_value(self):
        return self.own_choice("rename value", choice=self.pick, to=self.new_choice)

    def make_drop_value(self):
        return self.own_choice("drop value", choice=self.pick)

    def type_choice(self, what, **more):
        types = self.last_types() if self.stay else self.shape.types
        if not types:
            return None
        word = self.pick(types)
        return s.AlterType(0, 0, word, 0, s.Edit(0, 0, what, **{k: pick(self.shape.types[word]) for k, pick in more.items()}))

    def make_alter_type_add_value(self):
        return self.type_choice("add value", to=self.new_choice)

    def make_alter_type_rename_value(self):
        return self.type_choice("rename value", choice=self.pick, to=self.new_choice)

    def make_alter_type_drop_value(self):
        return self.type_choice("drop value", choice=self.pick)

    def make_alter_type_rename_to(self):
        return self.type_choice("rename to", to=lambda old: self.new_word(("Stage", "Grade", "Mood", "Step"), self.names()))

    def make_create_type(self):
        return s.CreateType(0, 0, self.new_word(("Stage", "Grade", "Mood", "Step"), self.names()), 0,
                            tuple((c, 0) for c in self.rng.sample(["open", "paid", "done", "a", "b"], self.pick([1, 2, 3]))))

    def make_drop_type(self):
        spare = [x for x in self.shape.types if not any(x in table.enums.values() for table in self.model.values())]
        return s.DropType(0, 0, self.pick(spare if spare and self.chance(0.8) else self.shape.types), 0) if self.shape.types else None

    def make_add_unique(self):
        table = self.table()
        if not table:
            return None
        able = [w for w, k in table.fields.items() if k[0] != "json"] or list(table.fields)
        both = table.ends and table.ends[2] and self.chance(0.7)
        names = table.ends[:2] if both else self.rng.sample(able, min(len(able), self.pick([1, 1, 2])))
        if self.stay and self.last[1] in able and not both:
            names = [self.last[1], *(w for w in names[1:] if w != self.last[1])]
        return self.edit(table, "add unique", name=self.new_rule(table), names=tuple(names))

    def make_add_check(self):
        table = self.table()
        rule = table and self.rule(table, self.last[1] if self.stay and self.chance(0.7) else None)
        return rule and self.edit(table, "add check", name=self.new_rule(table), value=rule)

    def make_drop_unique(self):
        table = self.table(lambda x: x.uniques)
        if table:
            names = self.pick(table.uniques)
            return self.edit(table, "drop unique", names=tuple(self.rng.sample(names, len(names))))

    def make_drop_check(self):
        table = self.table(lambda x: x.checks)
        return table and self.edit(table, "drop check", value=self.pick(table.checks))

    def make_drop_constraint(self):
        table = self.table(lambda x: x.names)
        return table and self.edit(table, "drop constraint", name=self.pick(table.names))

    def add_ends(self, both):
        """Any two references will do, as long as they're required and point at one table each. Most tables don't have two."""
        def able(table):
            return [w for w, k in table.fields.items() if k[0] == "row" and len(k[1]) == 1 and w not in table.optional
                    and not (both and w in table.back)]
        table = self.table(lambda x: len(able(x)) > 1 and (not x.ends or self.chance(0.05)))
        if table:
            a, b = self.rng.sample(able(table), 2)
            return self.edit(table, "add ends", value=t.NewEnds(a, b, both, self.new_way() if both and self.chance(0.6) else None, 0, 0))

    def make_add_from(self):
        return self.add_ends(False)

    def make_add_between(self):
        """Two links between the same rows in opposite orders only clash if there's a unique rule, and Postgres can't show a pair without one
        at all. So this mostly adds one first."""
        def pair(table, swapped):
            """Two references that can be the ends. With `swapped`, two rows have to have them the other way round."""
            ends = [w for w, k in table.fields.items() if k[0] == "row" and len(k[1]) == 1 and w not in table.optional]
            rows = self.rows.get(table.name, ())
            pairs = [(a, b) for a in ends for b in ends if a < b and table.fields[a] == table.fields[b] and
                     (not swapped or {(row[a], row[b]) for row in rows if row[a] != row[b]} & {(row[b], row[a]) for row in rows})]
            return pairs[0] if pairs and not (table.ends and table.ends[2]) else None
        for swapped in (True, False):
            table = self.chance(0.85) and self.table(lambda x: pair(x, swapped))
            if table:
                a, b = pair(table, swapped)
                steps = [self.edit(table, "drop ends", value=t.NewEnds(*table.ends, None, 0, 0))] if table.ends else []
                steps += [self.edit(table, "drop inverse", name=w) for w in (a, b) if w in table.back]
                steps += [self.edit(table, "add unique", names=(a, b))] if not any(set(names) == {a, b} for names in table.uniques) else []
                new, *self.next = *steps, self.edit(table, "add ends", value=t.NewEnds(a, b, True, None, 0, 0))
                return new
        return self.add_ends(True)

    def drop_ends(self, both):
        table = self.table(lambda x: x.ends and x.ends[2] == both)
        if table:
            a, b, _ = table.ends
            if self.chance(0.5 if both else 0.1):       # A pair is the same in either order, and a direction isn't.
                a, b = b, a
            return self.edit(table, "drop ends", value=t.NewEnds(a, b, both, None, 0, 0))

    def make_drop_from(self):
        return self.drop_ends(False)

    def make_drop_between(self):
        return self.drop_ends(True)

    def make_add_named_by(self):
        return self.edit_some("add named by", fits=lambda x, w: (not x.named_by or self.chance(0.1)))

    def make_drop_named_by(self):
        return self.edit_some("drop named by", fits=lambda x, w: w == x.named_by)

    def index_fields(self, table):
        able = [w for w, k in table.fields.items() if k[0] != "json"] or list(table.fields)
        fields = tuple(self.rng.sample(able, self.rng.randint(1, min(3, len(able)))))
        return fields, tuple(f for f in fields if self.chance(0.4))

    def make_create_index(self):
        table = self.table()
        if table:
            fields, old = self.index_fields(table), {i[0] for x in self.model.values() for i in x.indexes if i[0]}
            twice = any(i[1:] == fields for i in table.indexes)     # Then its name mustn't be wrong too.
            return t.CreateIndex(0, 0, self.new_word(("quick", "slow", "even"), old, sure=twice) if self.chance(0.6) else None, 0, table.name, 0, *fields)

    def make_drop_index(self):
        table = self.table(lambda x: x.indexes)
        if table:
            word, fields, down = self.pick(table.indexes)
            return s.DropIndex(0, 0, word, None, (), ()) if word and self.chance(0.6) else s.DropIndex(0, 0, None, table.name, fields, down)
