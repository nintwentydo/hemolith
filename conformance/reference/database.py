"""One database in memory. A request works on a copy, which replaces the real one only if every step works."""
import datetime
import time

from . import text as t
from .check import Change, Checker, Make, Read
from .errors import Refused
from .evaluate import MOST_WORK, Evaluator, Frame, show
from .schema import NOW, Schema
from .structure import Owing, Step, settle
from .values import ID, NULL, Ref, from_json, read_id, to_json



class State:
    """Everything a request can change."""

    def __init__(self, schema=None, rows=None, used=None):
        self.schema = schema or Schema()
        self.rows = rows or {}      # table, then ID, then field
        self.used = used or {}      # every ID a table has ever had

    def copy(self):
        return State(self.schema.copy(), {t: {i: dict(r) for i, r in rows.items()} for t, rows in self.rows.items()},
                     {t: set(ids) for t, ids in self.used.items()})

    def add_table(self, name):
        self.rows.setdefault(name, {})
        self.used.setdefault(name, set())


class Database:
    evaluator = Evaluator
    forgiven = frozenset()      # codes that don't stop a request when a row breaks a rule, so that a second reason comes out

    def __init__(self, most_work=MOST_WORK):
        self.state, self.most_work, self.last_id = State(), most_work, 0

    def open(self, schema, rows):
        """Starts again with these tables and rows. If anything's wrong with them, nothing changes."""
        state = State()
        work = Work(state, self)
        for plan in self.check(state, schema, {}):
            if isinstance(plan, Step) and plan.what == "create type":
                continue
            if not isinstance(plan, Make):
                raise Refused("syntax", "Only create table, create index and create type can go in a schema.")
            state.add_table(plan.table)
        for name, found in rows.items():
            if name not in state.schema.tables:
                raise Refused("unknown_table", f"There's no table called {name!r}.")
            for row in found:
                work.load(state.schema.tables[name], row)
        for name in state.rows:
            for id in state.rows[name]:
                work.check_row(Ref(name, id))
        work.finish()
        self.state = state

    def ask(self, text, params=None):
        """Runs one request. Gives the answer to its last statement, or None, and how many rows changed."""
        state = self.state.copy()
        plans = self.check(state, text, params or {})
        work, answer, changed = Work(state, self), None, 0
        for plan in plans:
            if isinstance(plan, (Read, Change)):
                settle(work)
            answer = None
            if isinstance(plan, Read):
                answer = work.evaluator.read(plan)
            elif isinstance(plan, Make):
                state.add_table(plan.table)
            elif isinstance(plan, Step):
                plan.run(work)
            else:
                changed += work.change(plan)
        settle(work)
        work.finish()
        self.state = state
        return answer, changed

    def check(self, state, text, params):
        return Checker(state.schema, params, text).request(t.parse(text))

    def dump(self):
        tables = self.state.schema.tables
        return {name: [{"id": id, **{f.name: to_json(row[f.name], f.type) for f in tables[name].fields.values()}}
                       for id, row in rows.items()] for name, rows in self.state.rows.items()}

    def new_id(self):
        """A UUIDv7. Each one is later than the last, even within a millisecond."""
        self.last_id = max(self.last_id + 1, time.time_ns() // 1_000_000 << 74)
        moment, rest = self.last_id >> 74, self.last_id & (1 << 74) - 1
        digits = f"{moment << 80 | 7 << 76 | (rest >> 62) << 64 | 2 << 62 | rest & (1 << 62) - 1:032x}"
        return "-".join((digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]))


class Work:
    """One request being carried out on a copy of the data."""

    def __init__(self, state, database):
        self.state, self.database = state, database
        self.evaluator = database.evaluator(state, database.most_work)
        self.moment = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        self.gone = set()
        self.owing = Owing()    # what the structure changes still have to show about the rows
        self.at = None          # where the statement is that's changing rows

    def refuse(self, why):
        """Refuses the statement that's running, or the whole request, because of a rule."""
        if why.code not in self.database.forgiven:
            why.at = self.at
            raise why

    def load(self, table, row):
        for name in row:
            if name != "id" and name not in table.fields:
                raise Refused("unknown_field", f"{table.name} has no {name!r}.")
        id = read_id(row["id"]) if isinstance(row.get("id"), str) else None
        if id is None:
            raise Refused("bad_value", f"Every row of {table.name} needs an ID that's a UUIDv7.")
        self.add(table, id, {f.name: from_json(row.get(f.name), f.type) for f in table.fields.values()})

    def add(self, table, id, row, at=None):
        if id in self.state.used[table.name]:
            raise Refused("id_taken", f"{table.name} has already used the ID {id}.", at)
        self.state.used[table.name].add(id)
        self.state.rows[table.name][id] = {"id": id, **row}

    # Changes

    def change(self, plan):
        self.at = plan.at
        self.evaluator.look_up_ones(*filter(None, (plan.where, *(n for _, n in plan.sets))))
        if plan.action == "insert":
            self.insert(plan)
            return 1
        rows = [r for r in self.evaluator.table(plan.table)
                if self.evaluator.value(plan.where, Frame({0: r})) is True]
        if plan.one and len(rows) != 1:
            raise Refused("not_one", f"{plan.action} one has to match exactly one {plan.table}, and it matched "
                          f"{len(rows)}. Nothing was changed.", plan.at)
        if plan.action == "delete":
            self.delete(rows)
        else:
            # Every new value is worked out from the old rows before any row changes.
            new = [{name: self.evaluator.value(n, Frame({0: r})) for name, n in plan.sets} for r in rows]
            for r, values in zip(rows, new):
                self.state.rows[r.table][r.id].update(values)
            for r in rows:
                self.check_row(r)
        return len(rows)

    def insert(self, plan):
        table = self.state.schema.tables[plan.table]
        given = {name: self.evaluator.value(n, Frame({})) for name, n in plan.sets}
        if "id" in given and given["id"] is None:
            raise Refused("needs_value", "The ID is missing. Leave it out, and Hemolith makes one.", plan.at)
        id = given.pop("id", None) or self.database.new_id()
        row = {f.name: self.moment if f.default is NOW else f.default for f in table.fields.values()}
        self.add(table, id, {**row, **given}, plan.at)
        self.check_row(Ref(table.name, id))

    def delete(self, rows):
        """Removes rows, and does what each reference to them says: cascade, set null, or wait and see."""
        waiting = list(rows)
        removed = set()
        references = self.state.schema.references()
        while waiting:
            row = waiting.pop()
            if row in removed:
                continue
            removed.add(row)
            for table, f in references:
                if f.on_delete == "cascade":
                    waiting += [r for r in self.evaluator.table(table.name) if self.evaluator.stored(r)[f.name] == row]
        for row in removed:
            del self.state.rows[row.table][row.id]
        self.gone |= removed
        cleared = []
        for table, f in references:
            if f.on_delete == "set null":
                for r in self.evaluator.table(table.name):
                    if self.evaluator.stored(r)[f.name] in removed:
                        self.evaluator.stored(r)[f.name] = None
                        cleared.append(r)
        for r in cleared:
            self.check_row(r)

    # Rules

    def check_row(self, ref):
        """Required fields and checks apply as each statement runs. Only a definite false fails a check."""
        table, row = self.state.schema.tables[ref.table], self.evaluator.stored(ref)
        for f in table.fields.values():
            if row[f.name] is None and not f.optional:
                self.refuse(Refused("needs_value", f"{table.name}.{f.name} needs a value."))
        for rule, said in table.checks:
            try:
                if self.evaluator.value(rule, Frame({0: ref})) is False:
                    raise Refused("check_failed", f"This breaks a rule of {table.name}, which is check ({said}).")
            except Refused as why:
                self.refuse(why)        # The rule might also not work out. Then the place it gives is in the check, and not in the request.

    def finish(self):
        """Unique rules and references are looked at once, at the end of the request."""
        self.at = None
        for table in self.state.schema.tables.values():
            for names in table.uniques:
                self.check_unique(table, names)
        blockers, missing = [], None
        for table, f in self.state.schema.references():
            count = 0
            for row in self.state.rows[table.name].values():
                target = row[f.name]
                if target is None or target.id in self.state.rows[target.table]:
                    continue
                if target in self.gone:
                    count += 1
                else:
                    missing = missing or f"{table.name}.{f.name} points at a {target.table} that isn't there."
            if count:
                blockers.append({"table": table.name, "field": f.name, "count": count})
        if blockers:
            said = " and ".join(f"{b['count']} in {b['table']}, through {b['field']}" for b in blockers)
            self.refuse(Refused("delete_blocked", f"Rows still point at what this deletes: {said}.", blockers=blockers))
        if missing:
            self.refuse(Refused("missing_row", missing))

    def check_unique(self, table, names):
        """Rows with a missing value never clash. On a two-way link, both orders are the same pair."""
        seen, ends = set(), table.ends
        both = ends and ends.both_ways and {ends.a, ends.b} <= set(names)
        for row in self.state.rows[table.name].values():
            values = [row[n] for n in names]
            if None in values:
                continue
            if both:
                rest = tuple(row[n] for n in names if n not in (ends.a, ends.b))
                key = frozenset((row[ends.a], row[ends.b])), rest
            else:
                key = tuple(values)
            if key in seen:
                self.refuse(Refused("unique_clash", f"Two rows of {table.name} have the same {' and '.join(names)}, which has "
                                    "to be unique."))
            seen.add(key)


def reply(answer, changed):
    """An answer in the form format.md describes."""
    if answer is None:
        return {"changed": changed}
    return {"columns": [[h, str(kind)] for h, kind in zip(answer.headings, answer.types)],
            "rows": [[show(v, kind) for v, kind in zip(row, answer.types)] for row in answer.rows.first()],
            "changed": changed}
