"""Asks a program every question and compares its answers. See README.md.

python3 conformance/run.py                      checks the reference
python3 conformance/run.py --target "command"   checks another program
"""
import argparse
import json
import random
import sys
from collections import Counter
from pathlib import Path

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from conformance import after  # noqa: E402
from conformance.compare import Loose, close, difference, is_vector, key, problem, show  # noqa: E402
from conformance.reader import BadQuestion, Codes, Label, Reader, known_readings  # noqa: E402
from conformance.targets import Program, Trouble  # noqa: E402

HERE = Path(__file__).resolve().parent
REFERENCE = f"{sys.executable} {HERE / 'reference' / 'serve.py'}"


class Wrong(Exception):
    """The program's reply isn't what the question expects."""


class NotBuilt(Exception):
    """The program says it can't do this yet."""


class Near:
    """A float in --- after whose name ends in `~`. The row then holds whatever close value the program saved."""

    def __init__(self, value):
        self.value = value


class Expected:
    """What the whole database should hold. It starts from the data set and follows each --- after."""

    def __init__(self, data):
        self.data, self.schema = data, data.schema.copy()
        self.labels = dict(data.labels)
        self.tables = {name: {row["id"]: row for row in rows} for name, rows in data.rows.items()}
        self.used = {name: set(rows) for name, rows in self.tables.items()}
        self.alike = set()      # The new two-way links that only differ from another in which end comes first.

    def said(self, id):
        """An ID as its label, if it has one."""
        return next((f"@{label}" for label, (_, known) in self.labels.items() if known == id), id)

    def values(self, table, given, pending=()):
        fields, found = self.schema.tables[table].fields, {}
        for said, value in given.items():
            name = said.removesuffix("~")
            if name in found or name != "id" and name not in fields:
                raise BadQuestion(f"--- after gives {table} a field it doesn't have, or the same one twice: {name}")
            if name != said and (name == "id" or str(fields[name].type) != "float" or value is None):
                raise BadQuestion(f"--- after says {said}, and only a float can be close enough.")
            found[name] = (self.data.unlabel(value, self.labels) if name == "id" else
                           self.data.stored(value, fields[name].type, "--- after", self.labels, pending))
            if name != said:
                found[name] = Near(found[name])
        return found

    def swapped(self, table, row):
        """A two-way link's row the other way round."""
        ends = self.schema.tables[table].ends if table in self.schema.tables else None
        return row | {ends.a: row[ends.b], ends.b: row[ends.a]} if ends and ends.both_ways else None

    def follow(self, step, actual):
        """Applies --- after. New rows take their IDs from the dump, if one there matches them."""
        after.follow([line for sign, line, _, _ in step.after or () if sign == "table"], self.schema, self.tables, self.used,
                     self.labels, step.ask, step.there)
        for name, rows in self.tables.items():
            ends = self.schema.tables[name].ends
            if self.alike & set(rows) and not (ends and ends.both_ways):
                raise BadQuestion(f"Two {name} rows only differed in which end came first, and now that counts. Over HTTP nobody could tell which "
                                  "was which until now, so give them IDs in the request that adds them, and in its --- after.")
        before = {name: set(rows) for name, rows in self.tables.items()}
        for sign, table, label, given in step.after or ():
            if sign in "-~":
                table, id = self.labels[label]
                if id not in self.tables.get(table, ()):
                    raise BadQuestion(f"--- after changes {label!r}, which was already gone.")
                if sign == "-":
                    del self.tables[table][id]
                else:
                    new = self.values(table, given)
                    self.tables[table][id] = self.tables[table][id] | {
                        name: self.settle(value, table, id, name, actual) for name, value in new.items()}
        after.check_said(self.tables, self.said)
        self.add_rows([(t, l, g) for sign, t, l, g in step.after or () if sign == "+"], before, actual)

    @staticmethod
    def settle(value, table, id, name, actual):
        """What a changed field should hold. A value that's only close enough becomes the one that was saved."""
        if not isinstance(value, Near):
            return value
        rows = actual.get(table)
        row = next((r for r in rows if isinstance(r, dict) and r.get("id") == id), {}) if isinstance(rows, list) else {}
        return row[name] if close(value.value, row.get(name)) else value.value

    def add_rows(self, new, before, actual):
        pending = {label: table for table, label, _ in new if label}
        for label in pending:
            self.labels.pop(label, None)
        wanted = []
        for table, label, given in new:
            if table not in self.schema.tables:
                raise BadQuestion(f"--- after adds a row to {table}, which isn't there.")
            blank = dict.fromkeys(self.schema.tables[table].fields)
            wanted.append((table, label, blank | self.values(table, given, pending)))
        fresh = {table: [row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
                         and row["id"] not in self.used.get(table, ())]
                 for table, rows in actual.items() if isinstance(rows, list)}
        found = self.match(wanted, fresh, {}, set())
        if found is None:
            table, label, row = next((w for w in wanted if self.match([w], fresh, {}, set()) is None), wanted[0])
            near = [r for r in fresh.get(table, ())]
            said = json.dumps(near[0], ensure_ascii=False) if near else "nothing new"
            raise Wrong(f"{table} should have a new row {plain(row)}, and it has {said}.")
        self.alike |= {row["id"] for (table, _, new), row in found if any(name == table and other == self.swapped(table, new) != new for name, _, other in wanted)}
        for (table, label, _), row in found:
            self.tables[table][row["id"]] = row
            self.used[table].add(row["id"])
            if label:
                self.labels[label] = table, row["id"]

    def match(self, wanted, fresh, names, taken):
        """Pairs each expected row with a new one. A label stands for the same ID everywhere."""
        if not wanted:
            return []
        table, label, row = wanted[0]
        for actual in fresh.get(table, ()):
            if (table, actual["id"]) in taken or not set(row) <= set(actual):
                continue
            guess = dict(names)
            if label and guess.setdefault(label, actual["id"]) != actual["id"]:
                continue
            types = self.types(table)
            if all(self.same(value, actual[name], guess, types.get(name, "")) for name, value in row.items()):
                rest = self.match(wanted[1:], fresh, guess, taken | {(table, actual["id"])})
                if rest is not None:
                    return [(wanted[0], {"id": actual["id"], **{n: actual[n] for n in row if n != "id"}}), *rest]
        return None

    def types(self, table):
        """The fields that hold floats or vectors. They're the only ones where 5 and 5.0 are the same."""
        kinds = {f.name: str(f.type) for f in self.schema.tables[table].fields.values()}
        return {name: kind for name, kind in kinds.items() if kind == "float" or is_vector(kind)}

    def same(self, value, actual, names, type=""):
        if isinstance(value, Label):
            return isinstance(actual, str) and names.setdefault(value.name, actual) == actual
        if isinstance(value, Near):
            return close(value.value, actual)
        if isinstance(value, dict) and isinstance(value.get("id"), Label):      # A reference that can name several tables.
            return (isinstance(actual, dict) and set(actual) == set(value) and actual["table"] == value["table"]
                    and self.same(value["id"], actual["id"], names))
        return key(type, value) == key(type, actual)

    def check(self, actual):
        """Compares every row of every table."""
        for name in self.tables:
            if not isinstance(actual.get(name), list):
                raise Wrong(f"The table {name} is gone.")
        for name in actual:
            if name not in self.tables:
                raise Wrong(f"There's a table called {name} that shouldn't be there.")
        for name, rows in self.tables.items():
            types = self.types(name)
            seen = {}
            for row in actual[name]:
                id = row.get("id") if isinstance(row, dict) else None
                if not isinstance(id, str) or id in seen:
                    raise Wrong(f"{name} has a row with no ID, or two with the same one: {json.dumps(row)[:200]}")
                if problem("id", id):
                    raise Wrong(f"{name} has a row whose ID isn't a UUIDv7 in lower case: {id}")
                seen[id] = row
            for id, row in rows.items():
                if id not in seen:
                    raise Wrong(f"{name} has lost the row {self.said(id)}, {plain(row)}.")
                if set(seen[id]) != set(row):
                    odd = ", ".join(sorted(set(seen[id]) ^ set(row)))
                    raise Wrong(f"The row {self.said(id)} of {name} has the wrong fields. Look at {odd}.")
                for field, value in row.items():
                    type = types.get(field, "")
                    if key(type, value) != key(type, seen[id][field]):
                        raise Wrong(f"The row {self.said(id)} of {name} should have {field} = {self.show(value)}, and "
                                    f"it has {self.show(seen[id][field])}.")
            for id, row in seen.items():
                if id not in rows:
                    raise Wrong(f"{name} has a row that shouldn't be there: {json.dumps(row, ensure_ascii=False)}")

    def show(self, value):
        return json.dumps(self.said(value) if isinstance(value, str) else value, ensure_ascii=False)


def plain(row):
    return json.dumps(row, ensure_ascii=False, default=lambda v: f"about {v.value}" if isinstance(v, Near) else f"@{v.name}")


def relabel(value, labels):
    """Labels for rows added earlier in the question, now that their IDs are known."""
    if isinstance(value, Label):
        if isinstance(labels[value.name][1], Label):
            raise BadQuestion(f"The label @{value.name} is used before its row is added.")
        return labels[value.name][1]
    if isinstance(value, list):
        return [relabel(v, labels) for v in value]
    if isinstance(value, dict):
        return {k: relabel(v, labels) for k, v in value.items()}
    if isinstance(value, Loose):
        return Loose(tuple((tuple(relabel(m, labels) for m in members), take) for members, take in value.groups))
    return value


def check_reply(step, reply, expected, codes):
    """Compares one reply. Whether the data changed is looked at separately."""
    error = reply.get("error")
    if error is not None:
        code = error["code"]
        if code == "not_built":
            raise NotBuilt
        meanings = codes.meanings(code)
        said = f"{code}: {error.get('message', '')}"
        if step.code is None:
            raise Wrong(f"It was refused with {said}")
        if code != step.exact if step.exact else step.code not in meanings:
            raise Wrong(f"It should be refused with {step.exact or step.code}, and it was refused with {said}")
        for word in step.mentions:
            if word not in str(error.get("message", "")):
                raise Wrong(f"The message should mention {word!r}. It says {error.get('message', '')!r}")
        if step.code == "delete_blocked":
            found = error.get("blockers")
            if not isinstance(found, list) or sorted(map(str, map(key_of, found))) != sorted(
                    map(str, map(key_of, step.blockers))):
                wanted = ", ".join(f"{b['table']}.{b['field']} {b['count']}" for b in step.blockers)
                raise Wrong(f"The blockers should be {wanted}, and they are {json.dumps(found)}.")
        if not step.misfits and error.get("misfits") is not None:
            raise Wrong(f"No row is to blame, so the reply shouldn't have misfits. It has {json.dumps(error['misfits'])}.")
        if step.misfits and key_of(relabel(step.misfits, expected.labels)) != key_of(error.get("misfits")):
            raise Wrong(f"The rows that don't fit should be {json.dumps(relabel(step.misfits, expected.labels))}, and they are "
                        f"{json.dumps(error.get('misfits'))}.")
        if not step.exact and code != step.code and len(meanings) > 1:
            codes.needed[code, step.code] += 1
        return
    if step.code is not None:
        raise Wrong(f"It should be refused with {step.code}, and it replied {json.dumps(reply, ensure_ascii=False)[:500]}")
    if step.columns is None:
        if "columns" in reply or "rows" in reply:
            raise Wrong("The request ends in a change, so the reply shouldn't have columns or rows.")
    else:
        wrong = difference(step.columns, relabel(step.rows, expected.labels), reply)
        if wrong:
            raise Wrong(wrong)
    changed = reply.get("changed")
    wanted = step.changed if step.changed is not None else 0 if step.after is None else changed
    if type(changed) is not int or changed != wanted:
        raise Wrong(f"changed should be {wanted if wanted is not None else 'a number'}, and it is {json.dumps(changed)}.")


def key_of(blocker):
    return key("", blocker)


def run_question(question, target, codes, shuffle=None):
    rows = question.data.rows
    if shuffle is not None and "search-ties" not in question.readings:      # There, the order they were added in counts.
        rows = {name: shuffle.sample(found, len(found)) for name, found in rows.items()}
    refused = target.open(question.data.schema_text, rows)
    if refused:
        if refused["error"].get("code") == "not_built":
            raise NotBuilt
        raise Wrong(f"The data set didn't load. {refused['error'].get('code')}: {refused['error'].get('message')}")
    expected = Expected(question.data)
    for number, step in enumerate(question.steps, 1):
        try:
            check_step(step, target, expected, codes)
        except (Wrong, Trouble) as error:
            raise Wrong(report(question, step, number, error)) from None


def check_step(step, target, expected, codes):
    reply = target.ask(step.ask, relabel(step.params, expected.labels))
    problem = None
    try:
        check_reply(step, reply, expected, codes)
    except Wrong as error:
        problem = str(error)
    # Even when the reply is wrong, say whether the data is too.
    try:
        actual = target.dump()
        expected.follow(step, actual)
        expected.check(actual)
    except Wrong as error:
        raise Wrong("\n".join(filter(None, (problem, str(error))))) from None
    if problem:
        raise Wrong(problem)


def report(question, step, number, error):
    several = f", ask {number} of {len(question.steps)}" if len(question.steps) > 1 else ""
    lines = [f"✗ {question.title}", f"  {question.file}:{step.line}{several}", "", indent(step.ask)]
    if step.params:
        lines.append(indent(f"with {json.dumps(relabel(step.params, {n: (0, '@' + n) for n in names(step.params)}))}"))
    if step.code:
        lines += ["", f"  Expected a refusal with {step.code}."]
    elif step.columns is not None:
        lines += ["", f"  Expected {show([h for h, _ in step.columns])}"]
        shown = [(m, take, len(members)) for members, take in step.rows.groups for m in members]
        lines += [f"    {show(relabel(m, {n: (0, '@' + n) for n in names(m)}))}"
                  + (f"  ({take} of {size})" if take < size else "") for m, take, size in shown[:12]]
        if len(shown) > 12:
            lines.append(f"    … and {len(shown) - 12} more")
    lines += ["", indent(str(error)), "", f"  why: {question.why}"]
    if question.readings:
        lines.append(f"  reading: {', '.join(question.readings)}")
    return "\n".join(lines) + "\n"


def names(value):
    if isinstance(value, Label):
        return {value.name}
    if isinstance(value, dict):
        return set().union(*map(names, value.values()))
    if isinstance(value, (list, tuple)):
        return set().union(*map(names, value))
    if isinstance(value, Loose):
        return set().union(*(names(m) for m, _ in value.groups))
    return set()


def indent(text):
    return "\n".join(f"    {line}" for line in text.splitlines())


def ask_all(questions, target, codes=None, shuffle=None, patience=None):
    """Asks every question. Gives (question, passed or failed or not built, what to print) for each.
    After `patience` replies that never came or made no sense, it gives up on the rest."""
    results, troubles, codes = [], 0, codes or Codes()
    for q in questions:
        try:
            run_question(q, target, codes, shuffle)
            results.append((q, "passed", ""))
        except NotBuilt:
            results.append((q, "not built", ""))
        except (Wrong, Trouble, BadQuestion) as error:
            text = str(error)
            if not text.startswith("✗"):
                text = f"✗ {q.title}\n  {q.file}:{q.line}\n\n{indent(text)}\n"
            results.append((q, "failed", text))
            troubles += target.process is None
            if patience and troubles >= patience:
                break
    try:
        target.close()
    except Trouble as error:
        results.append((None, "failed", f"✗ After the last question\n\n{indent(str(error))}\n"))
    return results


def arguments(args):
    parser = argparse.ArgumentParser(description="Ask a program every question and compare its answers.")
    parser.add_argument("--target", metavar="COMMAND", help="the program to check, instead of the reference")
    parser.add_argument("--only", metavar="TEXT", help="only questions with this in the title")
    parser.add_argument("--reading", metavar="NAME", help="only questions that depend on this reading")
    parser.add_argument("--file", metavar="NAME", help="only questions in this file")
    parser.add_argument("--codes", metavar="FILE", help="a JSON object from the program's error codes to ours (see format.md)")
    parser.add_argument("--allow-not-built", action="store_true", help="pass even if the program answers not_built")
    parser.add_argument("--timeout", type=float, default=20, metavar="SECONDS", help="how long to wait for a reply")
    parser.add_argument("--shuffle", type=int, metavar="SEED", help="load each table's rows in a random order")
    parser.add_argument("--folder", default=HERE, help="where questions/ and data/ are")
    return parser.parse_args(args)


def choose(questions, options):
    def wanted(q):
        return ((not options.only or options.only.lower() in q.title.lower())
                and (not options.reading or options.reading in q.readings)
                and (not options.file or q.file.removesuffix(".txt") == options.file.removesuffix(".txt")))
    return [q for q in questions if wanted(q)]


def main(args=None):
    options = arguments(args)
    if options.reading and options.reading not in known_readings():
        print(f"There's no reading called {options.reading!r} in readings.md.")
        return 1
    questions, problems = Reader(options.folder).read_all()
    for problem in problems:
        print(f"Can't use {problem}\n")
    if problems:
        print(f"{len(problems)} questions are written wrongly. Nothing was run.")
        return 1
    chosen = choose(questions, options)
    if not chosen:
        print("No questions to run, so this proves nothing.")
        return 1
    try:
        codes = Codes.read(options.codes) if options.codes else Codes()
        codes.find_exact(questions)
    except BadQuestion as error:
        print(f"Can't use the codes in {options.codes}. {error}")
        return 1
    target = Program(options.target or REFERENCE, options.timeout)
    shuffle = random.Random(options.shuffle) if options.shuffle is not None else None
    results = ask_all(chosen, target, codes, shuffle)
    for q, outcome, text in results:
        if text:
            print(text)
        if outcome == "not built":
            print(f"– {q.title}: not built")
    count = Counter(outcome for _, outcome, _ in results)
    print(f"{count['passed']} passed, {count['failed']} failed"
          + (f", {count['not built']} not built" if count["not built"] else ""))
    if codes.report():
        print(codes.report())
    return 1 if count["failed"] or count["not built"] and not options.allow_not_built else 0


if __name__ == "__main__":
    sys.exit(main())
