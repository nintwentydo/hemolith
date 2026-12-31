"""Reads questions and data sets in the form format.md describes, and refuses sloppy ones."""
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from . import after, compare
from .after import BadQuestion
from .compare import Loose, problem, row_problem, split_type
from .reference import text as t
from .reference.check import Checker
from .reference.errors import Refused
from .reference.schema import Schema
from .reference.structure_text import OWN
from .reference.values import from_json, to_json

HERE = Path(__file__).resolve().parent
sys.setrecursionlimit(20_000)       # A request can nest 128 levels, and reading one takes several calls for each.
PARTS = ("schema", "rows", "ask", "params", "answer", "answer any order", "answer tied", "refuse", "changed", "after",
         "sql", "sqlite", "postgres")


@dataclass
class Step:
    line: int
    ask: str
    params: dict = field(default_factory=dict)
    columns: list | None = None         # (heading, type)
    rows: Loose | None = None
    code: str | None = None
    exact: str | None = None            # the program's own code for that, if only one is right
    mentions: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    misfits: dict | None = None         # if there are none, the reply mustn't have any
    changed: int | None = None
    after: list | None = None
    sql: dict = field(default_factory=dict)
    there: Schema | None = None         # the structure after it, as the reference has it


@dataclass
class Question:
    title: str
    file: str
    line: int
    why: str = ""
    readings: tuple = ()
    data: "Data | None" = None
    steps: list = field(default_factory=list)


@dataclass(frozen=True)
class Label:
    """A row's label where its ID isn't known yet."""
    name: str


def words_in(page, heading):
    """The names in the first column of the tables under a heading."""
    text = (HERE / page).read_text().split(heading, 1)[1]
    text = re.split(r"\n#{2,3} ", text, maxsplit=1)[0] if heading.startswith("###") else text
    return {name for line in text.splitlines() if line.startswith("| `")
            for name in re.findall(r"`([a-z0-9_-]+)`", line.split("|")[1])}


def known_codes():
    return words_in("format.md", "### Error codes")


class Codes:
    """What a program's error codes mean in ours. One of its codes can stand for several of ours.

    It often has several codes for one of ours. `refusals` says which of its codes a refusal gets, or what a code means in one kind of
    place. See format.md."""
    def __init__(self, given=None, refusals=None):
        self.given = {theirs: (ours,) if isinstance(ours, str) else tuple(dict.fromkeys(ours)) for theirs, ours in (given or {}).items()}
        self.every, self.some, self.places = ((refusals or {}).get(part, {}) for part in ("every", "some", "places"))
        self.needed = Counter()     # (their code, ours) for each refusal that only passed because of a list

    @staticmethod
    def read(path):
        """Reads the file for `--codes`, and refusals.json if it's beside it. A slip in one could let a wrong code pass, so they have
        to be right."""
        path, known = Path(path), known_codes()
        given = read_json(read(path), "The file")
        if not isinstance(given, dict):
            raise BadQuestion("The file has to be a JSON object, from the program's codes to ours.")
        for theirs, ours in given.items():
            ours = [ours] if isinstance(ours, str) else ours
            if not isinstance(ours, list) or not ours or not all(isinstance(c, str) for c in ours):
                raise BadQuestion(f"{theirs!r} needs one of our codes, or a list of them.")
            for unknown in set(ours) - known:
                raise BadQuestion(f"{theirs!r} means {unknown!r}, which isn't one of the codes in format.md.")
        beside = path.with_name("refusals.json")
        refusals = read_json(read(beside), "refusals.json") if beside.exists() else {}
        if not isinstance(refusals, dict):
            raise BadQuestion("refusals.json has to be a JSON object.")
        for name, part in refusals.items():
            if name not in ("every", "some", "places") or not isinstance(part, dict) or not all(isinstance(x, dict) for x in part.values()):
                raise BadQuestion(f"refusals.json has every, some and places, and each one is an object of objects. {name!r} isn't.")
        for place, meanings in refusals.get("places", {}).items():
            for theirs, ours in meanings.items():
                if theirs not in {*given, *known} or ours not in known:
                    raise BadQuestion(f"In {place!r}, refusals.json says that {theirs!r} means {ours!r}. One of them isn't a code.")
        return Codes(given, refusals)

    def meanings(self, code, places=()):
        """What it can stand for. `places` says what kinds of place the error points at, because that can give it another meaning."""
        return tuple(self.places[x][code] for x in places if code in self.places.get(x, ())) or self.given.get(code, (code,))

    def find_exact(self, questions):
        """Gives each refusal in the questions the program's own code, where refusals.json has one. Every refusal in some files needs
        one, if several of the program's codes could mean what the question expects."""
        refusals, known = {}, {*self.given, *known_codes()}
        for q in questions:
            refusals.setdefault(q.file, {})[q.title] = [step for step in q.steps if step.code]
        for file, titles in [*self.every.items(), *self.some.items()]:
            for title, codes in titles.items():
                steps = refusals.get(file, {}).get(title)
                if steps is None:
                    raise BadQuestion(f"refusals.json has {title!r}, which isn't a question in {file}.")
                if not isinstance(codes, list) or len(codes) != len(steps):
                    raise BadQuestion(f"refusals.json needs a list with a code for each refusal in {title!r}, which has {len(steps)}. It has {json.dumps(codes)}.")
                for step, code in zip(steps, codes):
                    if not isinstance(code, str) or code not in known:
                        raise BadQuestion(f"refusals.json has {code!r} for {title!r}, which isn't one of the program's codes.")
                    step.exact = code
        fit = {code: {code} for code in known - self.given.keys()}      # each of our codes, to the program's that could mean it
        for theirs, ours in [*((theirs, one) for theirs, ours in self.given.items() for one in ours),
                             *((step.exact, step.code) for q in questions for step in q.steps if step.exact)]:
            fit.setdefault(ours, set()).add(theirs)
        for file in self.every:
            if file not in refusals:
                raise BadQuestion(f"refusals.json has {file}, which isn't one of the files.")
            for title, steps in refusals[file].items():
                for step in steps:
                    if not step.exact and len(fit.get(step.code, ())) > 1:
                        raise BadQuestion(f"refusals.json needs a code for {title!r}, {file}:{step.line}. "
                                          f"{', '.join(sorted(fit[step.code]))} can all mean {step.code}.")

    def report(self):
        """How many refusals needed a list. A long one could hide a real mistake, so this is always said."""
        if all(len(ours) == 1 for ours in self.given.values()):
            return ""
        n = self.needed.total()
        lines = [f"\n  {theirs} as {ours}: {count}" for (theirs, ours), count in self.needed.most_common()]
        return (f"{n} refusal{'s' * (n != 1)} passed only because --codes gives {'its' if n == 1 else 'their'} code several meanings"
                + (":" if n else ".") + "".join(lines))


def read(path):
    """A file's text as it is. Without `newline`, Python turns a carriage return inside a request into a line feed."""
    return path.read_text(newline="")


def known_readings():
    return words_in("readings.md", "# Where the design is silent")


def read_json(text, what, halves=False):
    try:
        return compare.read_json(text, halves)
    except ValueError as error:
        raise BadQuestion(f"{what} isn't JSON the runner can use: {text[:80]} ({error})") from None


class Data:
    """Tables and rows. Labels become fixed IDs, in the order the rows are written."""

    def __init__(self, schema, rows):
        self.schema_text = schema
        self.schema = Schema()
        add_tables(self.schema, schema, only_tables=True)
        self.labels = {}                                            # label to (table, ID)
        self.rows = {name: [] for name in self.schema.tables}       # in the form `open` uses
        found, table, names = [], None, []
        for line in rows.split("\n"):
            if not line.strip() or line.startswith("#"):
                continue
            first, _, rest = line.partition(" ")
            if first == "table":
                table, *names = rest.split()
                self.check_fields(table, names)
                continue
            if table is None:
                raise BadQuestion(f"This row comes before any table line: {line[:80]}")
            values = read_json(rest, f"Row {first}")
            if not isinstance(values, list) or len(values) != len(names):
                raise BadQuestion(f"Row {first} needs {len(names)} values, one for each field of {table}.")
            self.add_label(first, table, f"019b0000-0000-7000-8000-{len(self.labels) + 1:012x}")
            found.append((first, table, names, values))
        for label, table, names, values in found:
            fields = self.schema.tables[table].fields
            row = {"id": self.labels[label][1]}
            for name, f in fields.items():
                value = values[names.index(name)] if name in names else None
                row[name] = self.stored(value, f.type, f"Row {label}")
            self.rows[table].append(row)

    def check_fields(self, table, names):
        if table not in self.schema.tables:
            raise BadQuestion(f"The rows name a table the schema doesn't have: {table}")
        for name in names:
            if name not in self.schema.tables[table].fields or names.count(name) > 1:
                raise BadQuestion(f"The rows give {table} a field it doesn't have, or the same one twice: {name}")

    def add_label(self, label, table, id):
        if label in self.labels:
            raise BadQuestion(f"Two rows have the label {label!r}.")
        self.labels[label] = table, id

    def unlabel(self, value, labels, pending=()):
        """Turns "@A" into an ID and "@@A" into the text "@A", at any depth."""
        if isinstance(value, list):
            return [self.unlabel(v, labels, pending) for v in value]
        if isinstance(value, dict):
            return {k: self.unlabel(v, labels, pending) for k, v in value.items()}
        if not isinstance(value, str) or not value.startswith("@"):
            return value
        if value.startswith("@@"):
            return value[1:]
        if value[1:] in labels:
            return labels[value[1:]][1]
        if value[1:] in pending:
            return Label(value[1:])
        raise BadQuestion(f"There's no row with the label {value!r}. Write @@ for text that starts with @.")

    def stored(self, value, type, where, labels=None, pending=()):
        """The exact form a dump gives this value in. A label that's still to come stays a Label."""
        loading = labels is None        # A row to load can say -0.0, which is saved as 0.0. No program may give it back.
        labels = self.labels if loading else labels
        plain = self.unlabel(value, labels, pending)
        if isinstance(plain, Label):
            return {"table": pending[plain.name], "id": plain} if len(type.tables) > 1 else plain
        if type.name == "row" and len(type.tables) > 1 and isinstance(value, str):
            plain = {"table": labels[value[1:]][0], "id": plain} if value[1:] in labels else plain
        if type.name == "float" and not (loading and repr(plain) == "-0.0") and (wrong := problem("float", plain)):
            raise BadQuestion(f"{where} has a value that doesn't fit: {wrong}")
        try:
            return to_json(from_json(plain, type), type)
        except Refused as error:
            raise BadQuestion(f"{where} has a value that doesn't fit: {error.message}") from None


def add_tables(schema, text, only_tables=False, changes=False):
    """Adds the tables a request makes, so the runner knows the type of each field. `changes` follows what it does to the others
    as well, and gives the structure at the end. Any other statement still ends a list of changes."""
    try:
        checker, wanted = Checker(schema, {}, text), (t.Create, t.CreateIndex, *(OWN if changes else ()))
        for s in t.parse(text):
            if isinstance(s, wanted) or only_tables:
                checker.statement(s)
            elif changes:
                checker.changer.end_list()
        checker.request(())
        return checker.schema
    except Refused as error:
        raise BadQuestion(f"The tables don't load: {error.message}") from None


def writes(text):
    """Whether a request changes anything, as far as its words say."""
    try:
        return any(not isinstance(s, t.Select) for s in t.parse(text))
    except Refused:
        return False


class Reader:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.codes, self.readings, self.loaded = known_codes(), known_readings(), {}

    def data(self, name):
        if name not in self.loaded:
            rows = self.folder / "data" / f"{name}.rows"
            if not rows.exists():
                raise BadQuestion(f"There's no data set called {name!r}.")
            self.loaded[name] = self.load(read(rows), name)
        return self.loaded[name]

    def load(self, rows, name=None, schema=None):
        """Rows can name the tables they use with a first line of `schema shop`."""
        lines = [x for x in rows.split("\n") if x.strip() and not x.startswith("#")]
        if lines and lines[0].startswith("schema "):
            if schema is not None:
                raise BadQuestion("The rows name a schema, and the question has its own as well.")
            name = lines[0].split(None, 1)[1].strip()
            lines = lines[1:]
        if schema is None:
            if name is None:
                raise BadQuestion("These rows have no tables. Add --- schema, or a first line such as schema shop.")
            path = self.folder / "data" / f"{name}.sql"
            if not path.exists():
                raise BadQuestion(f"There are no tables in data/{name}.sql.")
            schema = read(path)
        return Data(schema, "\n".join(lines))

    def files(self):
        return sorted((self.folder / "questions").glob("*.txt"))

    def read_all(self):
        """Every question, and what's wrong with the ones that can't be used."""
        questions, problems, titles = [], [], {}
        for path in self.files():
            for found in self.read_file(path):
                if isinstance(found, str):
                    problems.append(found)
                    continue
                if found.title in titles:
                    problems.append(f"{found.file}:{found.line} has the same title as {titles[found.title]}")
                titles[found.title] = f"{found.file}:{found.line}"
                questions.append(found)
        return questions, problems

    def read_file(self, path):
        lines = read(path).rstrip("\n").split("\n")     # splitlines() would also cut at U+0085 and U+2028.
        starts = [i for i, line in enumerate(lines) if line.startswith("=== ")]
        head = self.head(lines[:starts[0]] if starts else lines)
        found = []
        for start, stop in zip(starts, [*starts[1:], len(lines)]):
            try:
                found.append(self.question(path.name, start + 1, lines[start:stop], head))
            except BadQuestion as error:
                found.append(f"{path.name}:{start + 1} {lines[start][4:].strip()}\n    {error}")
        return found

    def head(self, lines):
        """Lines such as `why: …`. A line with no such word carries on the one before."""
        found, last = {}, None
        for line in lines:
            if not line.strip() or line.startswith("#"):
                continue
            match = re.match(r"(data|why|reading):\s*(.*)", line.rstrip())
            if match:
                last = match[1]
                if last in found:
                    raise BadQuestion(f"There are two {last}: lines.")
                found[last] = match[2]
            elif last:
                found[last] += " " + line.strip()
            else:
                raise BadQuestion(f"This line should start with data:, why: or reading:. It says {line[:60]!r}")
        return found

    def question(self, file, line, lines, defaults):
        parts, at = [], 1
        while at < len(lines) and not lines[at].startswith("--- "):
            at += 1
        head = {**defaults, **self.head(lines[1:at])}
        for i in range(at, len(lines)):
            if lines[i].startswith("--- "):
                parts.append((lines[i][4:].strip(), line + i, []))
            elif not lines[i].startswith("#") or parts[-1][0] in ("ask", "schema"):
                # A file from Windows has a carriage return before each line feed. A request can mean to hold one.
                kept = parts[-1][0] in ("ask", "schema", "params")
                parts[-1][2].append(lines[i] if kept else lines[i].rstrip("\r"))
        question = Question(lines[0][4:].strip(), file, line, head.get("why", "").strip())
        if not question.why:
            raise BadQuestion("It has no why: line, so nobody can tell whether the answer is right.")
        question.readings = tuple(head.get("reading", "").replace(",", " ").split())
        for name in question.readings:
            if name not in self.readings:
                raise BadQuestion(f"There's no reading called {name!r}.")
        own = {name: "\n".join(body) for name, _, body in parts if name in ("schema", "rows")}
        if own:
            question.data = self.load(own.get("rows", ""), head.get("data"), own.get("schema"))
        elif head.get("data"):
            question.data = self.data(head["data"])
        else:
            raise BadQuestion("It has no data: line and no --- schema.")
        labels = dict(question.data.labels)
        for name, at, body in parts:
            if name not in ("schema", "rows"):
                self.part(question, name, at, body, labels)
        if not question.steps:
            raise BadQuestion("It doesn't ask anything.")
        for step in question.steps:
            self.finish(step)
        self.follow(question)
        return question

    def part(self, question, name, at, body, labels):
        word, _, rest = name.partition(" ")
        text = "\n".join(body).strip("\n")
        if word == "ask" and not rest:
            question.steps.append(Step(at, text))
            return
        if not question.steps:
            raise BadQuestion(f"--- {name} comes before any --- ask.")
        step = question.steps[-1]
        done = step.columns is not None or step.code or step.changed is not None
        if name == "params":
            if done or step.params:
                raise BadQuestion("--- params goes straight after --- ask, once.")
            step.params = question.data.unlabel(read_json(text, "--- params", halves=True), labels)
            if not isinstance(step.params, dict):
                raise BadQuestion("--- params needs a JSON object.")
        elif word == "answer" and rest in ("", "any order", "tied"):
            if done:
                raise BadQuestion("One --- ask has two results.")
            self.answer(question.data, step, rest, body, labels)
        elif word == "refuse":
            if done:
                raise BadQuestion("One --- ask has two results.")
            self.refusal(step, rest, body, lambda label: question.data.unlabel(label, labels))
        elif word == "changed" and re.fullmatch(r"\d{1,9}", rest, re.ASCII):
            if step.code or step.changed is not None:
                raise BadQuestion("--- changed is here twice, or it follows a refusal.")
            step.changed = int(rest)
        elif name == "after":
            if step.after is not None or not done or step.code:
                raise BadQuestion("--- after goes once, after an answer or --- changed.")
            step.after = self.after(body, labels)
        elif name in ("sql", "sqlite", "postgres"):
            if name in step.sql:
                raise BadQuestion(f"One --- ask has two --- {name} parts.")
            step.sql[name] = text
        else:
            raise BadQuestion(f"There's no part called --- {name}. Use one of {', '.join(PARTS)}.")

    def answer(self, data, step, order, body, labels):
        lines = [line.strip() for line in body]
        while lines and not lines[0]:
            lines.pop(0)
        if not lines:
            raise BadQuestion("The answer has no headings.")
        columns = json.loads(lines[0], object_pairs_hook=list) if self.is_json(lines[0]) else None
        if not columns or not all(isinstance(c, tuple) and isinstance(c[1], str) for c in columns):
            raise BadQuestion(f"The answer should start with its headings and types, and not {lines[0][:80]}")
        step.columns = [tuple(c) for c in columns]
        types = [kind for _, kind in columns]
        groups, takes = [[]], [None]
        for line in lines[1:]:
            if not line:
                if order == "tied" and groups[-1]:
                    groups.append([])
                    takes.append(None)
                continue
            take = re.fullmatch(r"take (\d{1,9})", line, re.ASCII)
            if take and order == "tied" and not groups[-1] and takes[-1] is None:
                takes[-1] = int(take[1])
                continue
            row = data.unlabel(read_json(line, "A row"), labels)
            if isinstance(row, list) and len(row) == len(types):
                row = [self.loosen(k, v) for k, v in zip(types, row)]
            wrong = row_problem(types, row)
            if wrong:
                raise BadQuestion(f"The expected row {line} can't be right. {wrong}.")
            groups[-1].append(row)
        if order == "tied":
            pairs = [(tuple(g), len(g) if n is None else n) for g, n in zip(groups, takes) if g or n]
            for members, take in pairs:
                if not 0 < take <= len(members):
                    raise BadQuestion(f"take {take} doesn't fit a group of {len(members)}.")
            step.rows = Loose(tuple(pairs))
        else:
            step.rows = Loose.any_order(groups[0]) if order else Loose.in_order(groups[0])

    @staticmethod
    def is_json(line):
        try:
            json.loads(line)
            return True
        except ValueError:
            return False

    def loosen(self, type, value):
        """Reads {"any order": [...]} where a list is expected."""
        name, items = split_type(type)
        if name != "list" or value is None:
            return value
        loose = isinstance(value, dict) and list(value) == ["any order"] and isinstance(value["any order"], list)
        members = value["any order"] if loose else value
        if not isinstance(members, list):
            return value
        if len(items) == 1:
            members = [self.loosen(items[0], v) for v in members]
        else:
            members = [[self.loosen(k, x) for k, x in zip(items, v)] if isinstance(v, list) and len(v) == len(items)
                       else v for v in members]
        return Loose.any_order(members) if loose else members

    def refusal(self, step, code, body, unlabel):
        if code not in self.codes:
            raise BadQuestion(f"There's no error code called {code!r}.")
        step.code = code
        for line in filter(None, map(str.strip, body)):
            blocked = re.fullmatch(r"blocked by (\w+)\.(\w+) (\d{1,9})", line, re.ASCII)
            misfits = re.fullmatch(r"misfits (\w+) (\d{1,9})((?: \S+)*)", line, re.ASCII)
            if line.startswith("mentions "):
                step.mentions.append(line[9:].strip())
            elif line == "misfits none" and step.misfits is None:
                step.misfits = {}
            elif misfits and step.misfits is None:
                step.misfits = after.read_misfits(misfits[1], int(misfits[2]), misfits[3].split(), unlabel)
            elif blocked:
                step.blockers.append({"table": blocked[1], "field": blocked[2], "count": int(blocked[3])})
            else:
                raise BadQuestion(f"After --- refuse, use mentions, blocked by or misfits. It says {line[:80]!r}")
        if code == "delete_blocked" and not step.blockers:
            raise BadQuestion("A blocked delete needs a line for each field in the way, such as blocked by Trip.place 2.")
        if step.blockers and code != "delete_blocked":
            raise BadQuestion(f"Only --- refuse delete_blocked can have blocked by, and this is {code}.")

    def follow(self, question):
        """Notes the structure after each step, and checks what the step says about it. Whatever blocks a delete has to be a reference in
        the tables there are by then, with a row in the way. --- after doesn't list the rules, so these come from the changes themselves."""
        schema, now = question.data.schema.copy(), question.data.schema
        for step in question.steps:
            there = now
            if step.after is not None or step.blockers:
                try:
                    there = add_tables(now.copy(), step.ask, changes=True)
                except BadQuestion:
                    if step.blockers:
                        raise
                    # The reference refuses what this step says works. Running the question shows that, so it isn't a slip in the question.
            step.there = now = now if step.code else there
            none = {name: {} for name in schema.tables}
            after.follow([line for sign, line, *_ in step.after or () if sign == "table"], schema, none, dict(none), {}, step.ask, step.there)
            references = {(table.name, f.name) for table, f in there.references()}
            named = [(b["table"], b["field"]) for b in step.blockers]
            for (table, name), b in zip(named, step.blockers):
                if (table, name) not in references:
                    raise BadQuestion(f"{table}.{name} can't block a delete, because the tables have no such reference.")
                if named.count((table, name)) > 1:
                    raise BadQuestion(f"blocked by names {table}.{name} twice.")
                if not b["count"]:
                    raise BadQuestion(f"{table}.{name} is only in the way if it has one row or more.")

    def after(self, body, labels):
        """Gives (sign, table or None, label or None, values or None) for each line."""
        found = []
        for line in filter(None, map(str.strip, body)):
            sign, _, rest = line.partition(" ")
            table = after.read_line(line)
            row = re.fullmatch(r"(\w+)(?: ([^\s{]+))? (\{.*\})", rest)
            changed = re.fullmatch(r"(\S+) (\{.*\})", rest)
            if table:
                found.append(("table", table, None, None))
            elif sign == "+" and row:
                found.append(("+", row[1], row[2], self.fields(row[3])))
                if row[2]:
                    if row[2] in labels:
                        raise BadQuestion(f"There's already a row with the label {row[2]!r}.")
                    labels[row[2]] = row[1], Label(row[2])
            elif sign == "-" and re.fullmatch(r"\S+", rest):
                found.append(("-", None, rest, None))
            elif sign == "~" and changed:
                found.append(("~", None, changed[1], self.fields(changed[2])))
            else:
                raise BadQuestion(f"This line in --- after makes no sense: {line[:80]}")
        for sign, _, label, _ in found:
            if sign in "-~" and label not in labels:
                raise BadQuestion(f"There's no row with the label {label!r}.")
            if sign in "-~" and sum(label == other for _, _, other, _ in found) > 1:
                raise BadQuestion(f"--- after names {label!r} twice.")
        return found

    def fields(self, text):
        found = read_json(text, "A line in --- after")
        if not isinstance(found, dict):
            raise BadQuestion(f"This should be a JSON object: {text[:80]}")
        return found

    def finish(self, step):
        if step.columns is None and step.code is None and step.changed is None:
            raise BadQuestion("An --- ask has no --- answer, --- refuse or --- changed.")
        if step.code is None and step.after is None and (writes(step.ask) or step.changed):
            raise BadQuestion("It changes something and has no --- after. Say what's different, or leave --- after "
                              "empty if nothing is.")
        if step.after is not None and step.changed is None:
            raise BadQuestion("It has --- after and no --- changed, so a wrong count would go unnoticed.")
