"""The same requests written in Hemolith's language, for the Python reference in `conformance/reference` to answer.

It knows nothing of SQLite and nothing of `truth.py`. Some requests can't be said in the language yet, such as a structure change or
the most rows a delete can reach. Those are counted and skipped, and the reference starts again from the rows as they are.
"""
import datetime
import json
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from conformance.reference.database import Database  # noqa: E402
from conformance.reference.errors import Refused  # noqa: E402

from talk import NOT_BUILT  # noqa: E402

MOST_ROWS = 400         # the reference reads every row for every step
DAY_ONE = datetime.date(1970, 1, 1)


class CannotSay(Exception):
    """There's no way to write this in the language."""


def spoken(shape, f, value):
    """A value in the form `conformance/format.md` gives."""
    if value is None:
        return None
    match f.kind:
        case "boolean":
            return value == "true"
        case "json":
            return json.loads(value)
        case "int":
            return int(value) if abs(int(value)) < 2**53 else value
        case "float":
            return struct.unpack(">d", int(value).to_bytes(8, "big"))[0]
        case "date":
            return (DAY_ONE + datetime.timedelta(int(value))).isoformat()
        case "time":
            return clock((datetime.datetime.min + datetime.timedelta(microseconds=int(value))).time())
        case "timestamp":
            moment = datetime.datetime(1970, 1, 1) + datetime.timedelta(microseconds=int(value))
            return f"{moment.date().isoformat()}T{clock(moment.time())}Z"
        case "references":
            number, _, id = value.partition("/")
            return id if len(f.list) == 1 else {"table": shape.numbered(int(number)).name, "id": id}
    return value


def clock(time):
    return time.strftime("%H:%M:%S") + (f".{time.microsecond:06d}".rstrip("0") if time.microsecond else "")


def schema_text(shape):
    return ";\n".join(table_text(t) for t in shape.tables)


def table_text(t):
    parts = []
    for f in t.fields:
        kind = f.kind
        if f.kind == "decimal":
            kind += f"({f.places})"
        elif f.kind == "enum":
            kind += "(" + ", ".join(f"'{c}'" for c in f.list) + ")"
        elif f.points:
            kind += f" {' | '.join(f.list)} on delete {f.on_delete or 'restrict'}"
        parts.append(f"{f.name} {kind}{' optional' if f.optional else ''}")
    if t.ends:
        word, middle = ("between", "and") if t.ends["both_ways"] else ("from", "to")
        parts.append(f"{word} {t.ends['first']} {middle} {t.ends['second']}")
    parts += [f"unique ({', '.join(names)})" for names in t.uniques]
    return f"create table {t.name} ({', '.join(parts)})"


class Language:
    def __init__(self):
        self.database, self.open_as = Database(), None

    def begin(self, runner):
        """Starts again if the last request was one that couldn't be said."""
        truth = runner.truth
        self.shape = truth.shape
        self.small = bool(truth.shape.tables) and sum(truth.count(t) for t in truth.shape.tables) <= MOST_ROWS
        if self.small and self.open_as is None:
            rows = {t.name: [{"id": id, **{f.name: spoken(truth.shape, f, v[f.name]) for f in t.fields}} for _, id, v in truth.rows(t)]
                    for t in truth.shape.tables}
            self.database.open(schema_text(truth.shape), rows)
            for t in truth.shape.tables:
                self.database.state.used[t.name] |= truth.used.get(t.number, set())
            self.open_as = truth.shape

    def finish(self, runner, refused, undone=False):
        """Holds what Hemolith did against what the reference does. Gives what's different, or None."""
        if undone:
            return None
        if not self.small:
            self.open_as = None
            return None
        try:
            text, params = self.write(runner)
        except CannotSay as why:
            runner.counts[f"not said in the language: {why}"] += 1
            self.open_as = None if refused is None else self.open_as
            return None
        if refused and refused["code"] in {"too_many_rows", "key_too_long"} | NOT_BUILT:
            runner.counts[f"not said in the language: {refused['code']}"] += 1
            return None
        step = runner.request["steps"][-1:]
        if refused and refused["code"] == "id_taken" and not runner.truth.is_used(step[0][1], step[0][2]):
            runner.counts["not said in the language: an ID that Hemolith made and nobody kept"] += 1
            return None
        runner.counts["answered by the reference too"] += 1
        try:
            if text:
                self.database.ask(text, params)
            said = None
        except Refused as why:
            said = why
        if (said and said.code) != (refused and refused["code"]):
            return f"the reference says {said.code + ': ' + said.message if said else 'fine'}, and Hemolith said {refused or 'fine'} to {text} {params}"
        if said and said.code == "delete_blocked":
            ours = sorted((b["table"], b["field"], b["count"]) for b in said.blockers)
            tables = {t.number: t for t in self.shape.tables}
            theirs = sorted((tables[b["table"]].name, next(f.name for f in tables[b["table"]].fields if f.slot == b["slot"]), b["count"])
                            for b in refused["blockers"])
            if ours != theirs:
                return f"the reference says these are in the way: {ours}, and Hemolith said {theirs}"
        if not said:
            return self.compare(runner.truth)
        return None

    def compare(self, truth):
        got = {name: {r["id"]: r for r in rows} for name, rows in self.database.dump().items()}
        for t in truth.shape.tables:
            want = {id: {"id": id, **{f.name: spoken(truth.shape, f, v[f.name]) for f in t.fields}} for _, id, v in truth.rows(t)}
            if want != got[t.name]:
                strange = next(id for id in want.keys() | got[t.name].keys() if want.get(id) != got[t.name].get(id))
                return f"in {t.name} the reference has {got[t.name].get(strange)}, and it should be {want.get(strange)}"
        return None

    # Writing a request

    def write(self, runner):
        params, lines, there = {}, [], None
        for step in runner.request["steps"]:
            if step[0] == "restructure":
                raise CannotSay("a structure change")
        # Which rows are there matters, because only `one(…)` can point into one of several tables, and it needs the row.
        there = {(t, id) for t in self.database.state.rows for id in self.database.state.rows[t]}
        for step in runner.request["steps"]:
            name = step[1].name
            if step[0] == "delete":
                ids = [runner.ids[runner.labels[step[1].number, n]] for n in step[2]]
                tests = " or ".join(f"id = {self.param(params, id)}" for id in ids) or "false"
                lines.append(f"delete from {name} where {tests}")
                there -= {(self.shape.numbered(n).name, id) for n, id in step[3]}
                continue
            _, t, id, full = step
            sets = [f"{f.name} = {self.value(params, f, full[f.name], there)}" for f in t.fields]
            if step[0] == "insert":
                if id is None:
                    raise CannotSay("an ID that Hemolith never made")
                lines.append(f"insert into {name} set {', '.join([f'id = {self.param(params, id)}', *sets])}")
                there.add((name, id))
            else:
                lines.append(f"update one {name} set {', '.join(sets)} where id = {self.param(params, id)}")
        return ";\n".join(lines), params

    @staticmethod
    def param(params, value):
        params[f"p{len(params)}"] = value
        return f"$p{len(params) - 1}"

    def value(self, params, f, value, there):
        if value is None:
            return "null"
        if f.kind == "json":
            return self.param(params, value)
        said = spoken(self.shape, f, value)
        if isinstance(said, dict):
            if (said["table"], said["id"]) not in there:
                raise CannotSay("one of several tables, before the row is there")
            return f"one({said['table']} where id = {self.param(params, said['id'])})"
        return self.param(params, said)
