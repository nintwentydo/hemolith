#!/usr/bin/env python3
"""Runs every example in the guide against a real server, and compares each answer with what the page shows.

    python3 docs/checks/guide.py [--program HEMOLITH] [--tool HEMOLITH-CLI] [PAGE ...]

Without --program it builds the server, and without --tool the command-line tool, if a page needs it. Without a PAGE it checks all of
docs/, and sends every request in codes.txt, which has one for each error code. codes.txt can be a PAGE too. `docs/checks/example/` shows how a page is written.

Each page gets a server and a database of its own, called shipping. Its blocks run in order, and what they change stays. If a page's
sh blocks start a server, those blocks use that one.

Whatever the check can't place is a problem, so that nobody takes it for checked. A block has to be in ``` marks, less than four spaces
in, and not in a quote or in HTML. Its answer comes right after it. A comment such as `<!-- not run: it never ends -->` is about the block
on the next line. If a comment can't be understood, no sh block under the same heading is run, and none after that.

If an sh block fails or can't be run, none of the page's later ones are. They could need what it was going to make. The shell only gets a
few of the caller's variables, and stops at a variable that nothing has set. See shell.py for what a block can't have in it.

Every query is also given to the reference in conformance/, which shares nothing with Hemolith. See second.py.

The settings, limits, error codes, word lists, links and words of a page are compared with the source. See facts.py. Private names that
mustn't be in the guide come from the environment variable PRIVATE_WORDS, with | between them.

Only two kinds of made-up value can stand in for a real one:

  - PASSWORD: 32 letters and digits, where a password that the server made came back. That's the `password` in an answer from /manage, or
    what a shell command prints that makes a user. In a request it's that user's password.
  - an ID that starts with 019: any UUIDv7, in a column of IDs, in the server's own words, or in what a shell prints. As a write_id it's
    a new one, because an old one is refused.

Anywhere else they stand for themselves. Each ID always stands for the same real one on its page, and no other. So if a page shows a new
row's ID and uses it later, that works.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

sys.dont_write_bytecode = True
WORKSPACE = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(WORKSPACE / "hemolith/program/checks")]

import facts  # noqa: E402
import pages  # noqa: E402
import refusals  # noqa: E402
import second  # noqa: E402
import shell  # noqa: E402
from real import Real, build, need_tested_disk, uuid7  # noqa: E402

CHECKS = Path(__file__).resolve().parent
UUID7 = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
MADE_ID = r"\b019[0-9a-f]{5}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b"
MADE_PASSWORD = r"\bPASSWORD\b"
LOGIN = r"(?<=['\"])([^'\":\s$]+):PASSWORD(?=['\"])"  # as in curl -u 'ann:PASSWORD'
A_PASSWORD = r"[A-Za-z0-9]{32}"
MAKES_PASSWORD = re.compile(r"\bhemolith setup\b|/manage\b")  # what a sh block has in it if it can print a password
AT_ONCE = 4
DATABASE = "shipping"


class Digits(str):
    """A number in an answer, with the digits it came with."""


def no_repeats(pairs):
    """Python would keep the last of two fields with the same name, and say nothing about the first."""
    found = dict(pairs)
    if len(found) < len(pairs):
        raise ValueError("this JSON has two fields with the same name")
    return found


def read_json(text):
    return json.loads(text, parse_int=Digits, parse_float=Digits, object_pairs_hook=no_repeats)


def is_same(a, b):
    """Whether two values from JSON are the same. To Python, `true` is 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(map(is_same, a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(is_same(a[name], b[name]) for name in a)
    return a == b


def has_ids(kind):
    """Whether a column of this type has IDs in it."""
    return bool(re.search(r"\bid\b|\btable_and_id\b", kind))


def without_spaces(text):
    """JSON as short as it can be, with everything in it as it was. Text that isn't JSON comes back unchanged."""
    try:
        read_json(text)
    except ValueError:
        return text
    return re.sub(r'"(?:[^"\\]|\\.)*"|\s+', lambda m: m[0] if m[0][0] == '"' else "", text)


def written(value):
    """JSON with one space after each comma and colon, and every number as it came."""
    match value:
        case Digits():
            return str(value)
        case dict():
            return "{" + ", ".join(f"{written(k)}: {written(v)}" for k, v in value.items()) + "}"
        case list():
            return "[" + ", ".join(map(written, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def as_cell(kind, value):
    """A value as a cell of a table shows it."""
    if value is None:
        return "*missing*"
    if kind == "json" or isinstance(value, (list, dict, bool)):
        return written(value)
    # Text that looks like the word for a missing value gets quotes around it, or nobody could tell them apart.
    return f'"{value}"' if re.fullmatch(r'"*\*missing\*"*', str(value)) else str(value)


def tidy_cell(kind, cell):
    """A cell from a page. Spaces inside JSON don't count."""
    if cell != "*missing*" and (kind in ("json", "table_and_id") or kind.startswith("list")):
        try:
            return written(read_json(cell))
        except ValueError:
            pass
    return cell


def as_row(cells):
    return "| " + " | ".join(cell.replace("|", "\\|") for cell in cells) + " |"


class MadeUp:
    """What the made-up values on one page stand for."""

    def __init__(self):
        self.real = {}  # the ID on the page, then the real one
        self.new_password = None  # the last one that came back

    def fill_in(self, text):
        """A request from the page, with the real values in it. An ID that hasn't come back yet is one the page chose."""
        for made in re.finditer(rf"\bwrite_id\W{{1,8}}({MADE_ID})", text):
            self.real.setdefault(made[1], uuid7())
        return re.sub(MADE_ID, lambda m: self.real.setdefault(m[0], m[0]), text)

    def fits(self, shown, got, ids=False, password=False):
        """Whether what came back is what the page shows, and remembers what its made-up values stood for.

        `ids` and `password` say whether there can be one here that the page hasn't had before.
        """
        pattern, names, end = "", [], 0
        for made in re.finditer(f"{MADE_ID}|{MADE_PASSWORD}", shown):
            pattern += re.escape(shown[end : made.start()])
            end = made.end()
            if made[0] == "PASSWORD":
                pattern += f"({A_PASSWORD})" if password else made[0]
            elif made[0] in self.real:
                pattern += re.escape(self.real[made[0]])
            elif not ids:
                pattern += re.escape(made[0])
            elif made[0] in names:
                pattern += rf"(?P=id{names.index(made[0])})"
            else:
                pattern += rf"(?P<id{len(names)}>{UUID7})"
                names.append(made[0])
        found = re.fullmatch(pattern + re.escape(shown[end:]), got)
        if not found:
            return False
        new = {name: found[f"id{i}"] for i, name in enumerate(names)}
        if len({*self.real.values(), *new.values()}) < len(self.real) + len(new):
            return False  # Two IDs on the page can't be the same one.
        self.real |= new
        if password and re.search(MADE_PASSWORD, shown):
            self.new_password = next(value for value in reversed(found.groups()) if value not in new.values())
        return True

    def fits_json(self, shown, got, ids=True, password=False):
        """The same for JSON that's been read."""
        if type(shown) is not type(got):
            return False
        if isinstance(shown, dict):
            return list(shown) == list(got) and all(self.fits_json(shown[name], got[name], ids, name == "password") for name in shown)
        if isinstance(shown, list):
            return len(shown) == len(got) and all(self.fits_json(a, b, ids) for a, b in zip(shown, got))
        return self.fits(shown, got, ids, password) if isinstance(shown, str) else shown == got

    def fits_answer(self, shown, got):
        """The same for the text of an answer from the server. Only spaces outside its strings don't count."""
        try:
            page, real = read_json(shown), read_json(got)
        except ValueError:
            return False
        if not isinstance(page, dict) or not isinstance(real, dict) or list(page) != list(real):
            return False
        # In a row, the type says where an ID can be. Those come first, because an ID that's been seen once can be anywhere.
        rows, real_rows = (answer.pop("rows", None) or [] if "columns" in real else [] for answer in (page, real))
        kinds = [has_ids(column["type"]) for column in real.get("columns", [])]
        return (len(rows) == len(real_rows) and all(len(a) == len(b) == len(kinds) and all(map(self.fits_json, a, b, kinds)) for a, b in zip(rows, real_rows))
                and self.fits_json(page, real) and self.fits(without_spaces(shown), without_spaces(got), True, True))

    def fits_printed(self, shown, got, password):
        """The same for what a shell printed, where every space counts. A line of JSON is an answer from the server."""
        lines = zip(shown.split("\n"), got.split("\n"))
        return all(self.fits_answer(a, b) for a, b in lines if b.startswith("{")) and self.fits(shown, got, True, password)


@dataclass
class Outcome:
    """How a request went."""

    code: str | None = None
    message: str = ""
    columns: list | None = None  # (name, type)
    rows: list | None = None
    changed: int = 0

    @staticmethod
    def read(body):
        """An answer from /query, or a ValueError if it isn't one."""
        answer = read_json(body)
        if "error" in answer:
            return Outcome(answer["error"]["code"], answer["error"]["message"])
        if list(answer)[-1] != "complete" or answer["complete"] is not True:
            raise ValueError(f"an answer with no end: {body[:300]}")
        columns = [(c["name"], c["type"]) for c in answer["columns"]] if "columns" in answer else None
        return Outcome(None, "", columns, answer.get("rows"), int(answer["changed"]))

    def show(self):
        """The same as a page would write it."""
        if self.code:
            return f"Refused: {self.code}\n{self.message}"
        lines = []
        if self.changed or self.columns is None:
            lines.append("*Done.*" if not self.changed else f"*{self.changed} row{'s' * (self.changed != 1)} changed.*")
        if self.rows:
            kinds = [kind for _, kind in self.columns]
            lines += [as_row([name for name, _ in self.columns]), as_row(["---"] * len(kinds))]
            lines += [as_row(map(as_cell, kinds, row)) for row in self.rows]
        elif self.rows is not None:
            lines.append("*No rows.*")
        return "\n".join(lines)


@dataclass
class Report:
    """What there is to say about one page."""

    name: str
    problems: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    counts: dict = field(default_factory=dict)

    def problem(self, line, what, shown=None, got=None):
        text = f"PROBLEM  {self.name}:{line}  {what}"
        if shown is not None:
            text += f"\n  the page has:\n{indented(shown)}"
        if got is not None:
            text += f"\n  what came back:\n{indented(got)}"
        self.problems.append((line, text))

    def note(self, line, what):
        self.notes.append((line, f"note     {self.name}:{line}  {what}"))

    def count(self, what, n=1):
        self.counts[what] = self.counts.get(what, 0) + n


def indented(text):
    return "\n".join("    " + line for line in text.rstrip("\n").split("\n"))


def show_page(shown):
    """What a page shows, on its own."""
    if shown.code:
        return f"Refused: {shown.code}\n{shown.message}"
    lines = [] if shown.changed is None else ["*Done.*" if not shown.changed else f"*{shown.changed} row{'s' * (shown.changed != 1)} changed.*"]
    if shown.rows:
        lines += [as_row(shown.columns), as_row(["---"] * len(shown.columns)), *(as_row(cells) for _, cells in shown.rows)]
    elif shown.rows is not None:
        lines.append("*No rows.*")
    return "\n".join(lines)


def differences(shown, got, made_up, any_order=False):
    """Every way in which an answer isn't what the page shows, as (line, what)."""
    if got.code:
        if not shown.code:
            return [(shown.line, "it was refused")]
        found = [] if got.code == shown.code else [(shown.line + 1, f"the code is {got.code}, and the page has {shown.code}")]
        if not made_up.fits(shown.message, got.message, ids=True):
            found.append((shown.line + 2, "the message is different"))
        return found
    if shown.code:
        return [(shown.line + 1, "it wasn't refused")]
    found = []
    if shown.changed is not None and shown.changed != got.changed:
        found.append((shown.line, f"it changed {got.changed} rows, and the page says {shown.changed}"))
    if shown.rows is None:
        return found + ([(shown.line, "it gave an answer with columns, and the page doesn't show it")] if got.columns is not None else [])
    if got.columns is None:
        return [*found, (shown.line, "it ended in a change, so it gave no rows, and the page shows some")]
    if shown.columns is not None and shown.columns != [name for name, _ in got.columns]:
        return [*found, (shown.line, "the headings are different")]
    kinds = [kind for _, kind in got.columns]
    page_rows = [(line, list(map(tidy_cell, kinds, row))) for line, row in shown.rows]
    real_rows = [list(map(as_cell, kinds, row)) for row in got.rows]
    if any_order:
        page_rows.sort(key=lambda row: row[1])
        real_rows.sort()
    for (line, want), have in zip(page_rows, real_rows):
        wrong = [name for (name, kind), w, h in zip(got.columns, want, have) if not made_up.fits(w, h, ids=has_ids(kind))]
        if wrong or len(want) != len(have):
            found.append((line, f"this row is different, in {', '.join(wrong) or 'how many cells it has'}"))
    if len(page_rows) != len(real_rows):
        found.append((shown.line, f"it gave {len(real_rows)} rows, and the page shows {len(page_rows)}"))
    return found


def second_cell(kind, value, cell):
    """A value from the reference as a cell. It writes some floats and JSON in another way, so the same value gets the page's words."""
    if value is not None and re.search(r"\bfloat\b|\bjson\b", kind):
        try:
            if is_same(json.loads(cell, object_pairs_hook=no_repeats), value):
                return cell
        except ValueError:
            pass
    return as_cell(kind, value)


class Session:
    """One page, with the server it runs on."""

    def __init__(self, page, report, server, reference, folder):
        self.page, self.report, self.server, self.reference = page, report, server, reference
        self.client, self.made_up = server.client(timeout=60), MadeUp()
        # The reference makes other IDs, so the page's made-up ones stand for something else there.
        self.second_made_up, self.write_ids = MadeUp(), set()
        sh = [step.body for step in page.steps if step.kind == "sh"]
        self.has_own_server = shell.runs_a_server(sh)
        self.broken = None  # the line of the first sh block that failed
        self.skipped = False  # whether that has kept another from being run
        self.shell = shell.Shell(folder, server.program, shell.free_port() if self.has_own_server else str(server.port)) if sh else None

    def ask(self, query, parameters=None):
        body = f'{{"database":{json.dumps(DATABASE)},"query":{json.dumps(query, ensure_ascii=False)}'
        if parameters:
            body += ',"parameters":{' + ",".join(f"{json.dumps(name)}:{value}" for name, value in parameters.items()) + "}"
        _, got = self.client.send((body + "}").encode())
        return Outcome.read(got.decode())

    def load(self, line, name):
        path = CHECKS / f"{name}.txt"
        if not path.is_file():
            self.report.problem(line, f"there's no sample data called {name}")
            return
        for request in re.split(r"^---\n", path.read_text(), flags=re.M):
            got = self.ask(request)
            if got.code:
                self.report.problem(line, f"the sample data was refused:\n{request}", None, got.show())
            answer = self.reference.ask(request, {})
            if isinstance(answer[0], str):
                self.report.problem(line, f"the reference refused the sample data with {answer[0]}: {answer[1]}\n{request}")

    def sql(self, step):
        self.report.count("sql blocks")
        got = self.ask(self.made_up.fill_in(step.body), {k: self.made_up.fill_in(v) for k, v in step.parameters.items()})
        shown = step.shown
        if shown is None:
            self.report.problem(step.line, "this is what it gave", None, got.show())
            return
        any_order = self.has_any_order(step.line, step.body, max(len(shown.rows or []), len(got.rows or [])))
        found = differences(shown, got, self.made_up, any_order)
        for line, what in found[:1]:
            others = "".join(f"\n  and on line {n}, {also}" for n, also in found[1:])
            self.report.problem(line, what + others, show_page(shown), got.show())
        if not found and shown.changed is None and got.changed:
            self.report.note(step.line, f"it changed {got.changed} rows too, and the page doesn't say so")
        self.second_opinion(step.line, step.body, step.parameters, shown, got)

    def has_any_order(self, line, query, rows):
        if rows < 2 or not pages.has_any_order(query):
            return False
        self.report.problem(line, "it shows more than one row and has no `order by`, so the rows could come in another order")
        return True

    # --- The second opinion ---

    def second_opinion(self, line, query, parameters, shown, got):
        """Asks the reference, and compares its answer with the page."""
        if self.reference.stopped:
            self.report.note(line, f"no second opinion any more. {self.reference.stopped}")
            self.report.count("without a second opinion")
            return
        try:
            answer = self.reference.ask(self.second_made_up.fill_in(query), {k: self.second_made_up.fill_in(v) for k, v in parameters.items()})
        except second.Unable as e:
            self.report.note(line, f"no second opinion on this block: {e}")
            self.report.count("without a second opinion")
            if got.code is None and second.can_change(query):
                self.reference.stopped = f"The block on line {line} changes something, and the reference can't"
            return
        self.report.count("with a second opinion")
        found = self.reference_differences(shown, answer, pages.has_any_order(query))
        for what in found:
            self.report.problem(line, f"the reference in conformance/ disagrees: {what}", show_page(shown))
        if found and second.can_change(query):
            self.reference.stopped = f"The reference did something else on line {line}"

    def reference_differences(self, shown, answer, any_order):
        if isinstance(answer[0], str):
            if not shown.code:
                return [f"it refuses this with {answer[0]}: {answer[1]}"]
            return [] if self.reference.same_code(answer[0], shown.code) else [f"its code is {answer[0]}: {answer[1]}"]
        columns, groups, changed = answer
        if shown.code:
            return ["it doesn't refuse this"]
        if shown.changed is not None and shown.changed != changed:
            return [f"it changed {changed} rows"]
        if columns is None or shown.rows is None:
            return ["it gives rows"] if columns is not None else ["it gives no rows"] if shown.rows is not None else []
        if shown.columns is not None and shown.columns != [name for name, _ in columns]:
            return [f"its headings are {as_row([name for name, _ in columns])}"]
        kinds, page_rows = [kind for _, kind in columns], [row for _, row in shown.rows]
        if len(page_rows) != sum(take for _, take, *_ in groups):
            return [f"it gives {sum(take for _, take, *_ in groups)} rows"]
        at = 0
        for members, take, is_loose, has_loose_list in groups:
            for row in page_rows[at : at + take]:
                cells = [tidy_cell(kind, cell) for kind, cell in zip(kinds, row)]
                hit = next((m for m in members if len(row) == len(m) and all(self.second_made_up.fits(c, second_cell(k, v, c), ids=has_ids(k)) for k, v, c in zip(kinds, m, cells))), None)
                if hit is None:
                    return [f"it has {' or '.join(as_row(map(as_cell, kinds, m)) for m in members[:3])} in place of {as_row(row)}"]
                members = [m for m in members if m is not hit]
            at += take
            if is_loose and not any_order:
                return ["it says that some of these rows tie, so they could come in another order"]
            if has_loose_list:
                return ["it says that a list in here has no `order by` inside its brackets, so its values could come in another order"]
        return []

    # --- Requests in JSON ---

    def json(self, step):
        self.report.count("json requests")
        _, got = self.client.post(step.to, self.fill_in_passwords(self.made_up.fill_in(step.body)).encode())
        got = got.decode()
        if step.shown is None:
            self.report.problem(step.line, "this is what came back", None, got)
        elif not self.made_up.fits_answer(step.shown.printed, got):
            self.report.problem(step.shown.line, "the answer is different", step.shown.printed, got)
        self.remember_password(step.body)
        if step.to != "/manage":
            self.second_json(step, got)

    def second_json(self, step, got):
        try:
            request, answer = json.loads(step.body), Outcome.read(got)
            self.has_any_order(step.line, request["query"], len(answer.rows or []))
            shown = Outcome.read(step.shown.printed)
            parameters = {name: written(value) for name, value in read_json(step.body).get("parameters", {}).items()}
        except (ValueError, KeyError, AttributeError):
            return  # What's wrong with the answer has been said, and a request that isn't JSON can't be asked twice.
        # A refusal here can be about HTTP, and a write that's sent again doesn't happen again. The reference knows neither.
        is_again = request.get("write_id") in self.write_ids
        self.write_ids |= {request["write_id"]} if "write_id" in request else set()
        if answer.code or is_again:
            self.report.note(step.line, f"no second opinion on this request, because it {'was sent before' if is_again else 'was refused'}")
            self.report.count("without a second opinion")
            return
        kinds = [kind for _, kind in shown.columns or []]
        rows = None if shown.rows is None else [(step.line, list(map(as_cell, kinds, row))) for row in shown.rows]
        on_page = pages.Shown(step.line, shown.changed, None if shown.columns is None else [name for name, _ in shown.columns], rows)
        self.second_opinion(step.line, request["query"], parameters, on_page, answer)

    # --- Shell blocks ---

    def sh(self, step):
        if self.broken:
            # It could need a variable or a folder that isn't there now, and nobody knows what it does without.
            if not self.skipped:
                self.report.problem(step.line, f"no sh block from here on was run, because the one on line {self.broken} failed")
            self.skipped = True
            return
        self.report.count("sh blocks")
        ran = self.shell.run(self.shell.fill_in(self.fill_in_passwords(self.made_up.fill_in(step.body))))
        if ran.refused:
            self.report.problem(step.line, f"none of this block was run: {ran.refused}", None, ran.complained or None)
        self.say_failed(step.line, ran.failed, ran.complained)
        if ran.refused or ran.failed:
            self.broken = step.line
        if ran.refused:
            return
        if step.shown is None:
            if ran.printed.strip():
                self.report.note(step.line, f"it printed something that the page doesn't show:\n{indented(ran.printed)}")
        elif not self.made_up.fits_printed(step.shown.printed.rstrip("\n"), ran.printed.rstrip("\n"), bool(MAKES_PASSWORD.search(step.body))):
            self.report.problem(step.shown.line, "it printed something else", step.shown.printed, ran.printed + (f"(and on standard error)\n{ran.complained}" if ran.complained else ""))
        self.remember_password(step.body)
        if not self.has_own_server and not self.reference.stopped and re.search(r"\b(insert into|update|delete from|create|alter|drop)\b", step.body, re.I):
            self.reference.stopped = f"The sh block on line {step.line} can change something, and the reference doesn't run those"

    def say_failed(self, line, failed, complained):
        for code, command in failed:
            self.report.problem(line, f"this command failed with {code}: {command}", None, complained or "nothing on standard error")

    def fill_in_passwords(self, text):
        def login(m):
            name = unquote(m[1])
            if name not in self.server.passwords:
                raise ValueError(f"the page uses PASSWORD for {name}, and nothing on it made that user")
            return f"{m[1]}:{self.server.passwords[name]}"
        return re.sub(LOGIN, login, text)

    def remember_password(self, request):
        user = re.search(r'"user"\s*:\s*"([^"]+)"', request)
        if user and self.made_up.new_password:
            self.server.passwords[user[1]] = self.made_up.new_password
        self.made_up.new_password = None

    def run(self):
        for line, name in self.page.data:
            self.load(line, name)
        if self.has_own_server and any(step.kind != "sh" for step in self.page.steps):
            self.report.note(1, "this page starts a server of its own, and its sql and json blocks went to the check's server")
        for step in self.page.steps:
            try:
                {"sql": self.sql, "json": self.json, "sh": self.sh}[step.kind](step)
            except (OSError, ValueError, RuntimeError) as e:
                self.report.problem(step.line, f"the check stopped here, and ran nothing after this block: {type(e).__name__}: {e}")
                return
        if self.shell:
            self.say_failed(max(step.line for step in self.page.steps if step.kind == "sh"), self.shell.failed_jobs(), "")

    def close(self):
        if self.shell:
            self.shell.close()


def check_page(path, name, program, template, parts, entries):
    """Everything about one page, on a server of its own."""
    page = pages.read(name, path.read_text())
    report = Report(name)
    facts.check(path, page, report, entries)
    for line, what in page.problems:
        report.problem(line, what)
    for line, kind, reason in page.not_run:
        report.note(line, f"this {kind} block isn't run: {reason}")
        report.count("not run")
    if page.steps:
        try:
            run_page(page, report, program, template, parts)
        except (Exception, SystemExit) as e:  # One page that breaks shouldn't hide what the others have to say.
            report.problem(1, f"the check stopped here: {type(e).__name__}: {e}")
    return report


def copy_of(template):
    """A folder with the same databases in it, and the passwords that go with them."""
    folder = Path(tempfile.mkdtemp(prefix="hemolith-guide-", dir=os.environ.get("CHECK_FOLDER"))).resolve()
    # Where the filesystem can, the copy shares its blocks with the first one, so nothing has to be written again.
    subprocess.run(["cp", "-a", "--reflink=auto", template.data, folder / "data"], check=True)
    return folder, dict(template.passwords)


def run_page(page, report, program, template, parts):
    there = folder, _ = copy_of(template)
    with Real(program, there=there) as server:
        server.is_mine = True  # So it removes its folder at the end.
        server.start()
        session = Session(page, report, server, second.Second(*parts), folder)
        try:
            session.run()
        finally:
            session.close()
            if not server.alive():
                report.problem(1, f"the server stopped with {server.process.returncode}. The end of its log:\n{server.log()[-2000:]}")
            elif server.odd_lines():
                report.problem(1, "the server's log has lines it doesn't write on a good day:\n" + "\n".join(server.odd_lines()[:5]))


def load_sample(program, template):
    """A copy of the template with the sample data in it, for the requests in codes.txt."""
    there = copy_of(template)
    with Real(program, there=there) as server:
        server.start()
        client = server.client(timeout=60)
        for request in re.split(r"^---\n", (CHECKS / "shipments.txt").read_text(), flags=re.M):
            status, got = client.send(json.dumps({"database": DATABASE, "query": request}).encode())
            if status != 200:
                raise ValueError(f"the sample data was refused: {got}")
        client.close()
        server.stop()
    return server


def check_refusals(program, loaded, entries, name):
    """The requests that share a server."""
    report = Report(name)
    refusals.check_all_there(report, entries, set(facts.codes()))
    with Real(program, there=copy_of(loaded)) as server:
        server.is_mine = True
        server.start()
        refusals.check_shared(report, entries, server)
        if not server.alive():
            report.problem(1, f"the server stopped with {server.process.returncode}. The end of its log:\n{server.log()[-2000:]}")
        elif server.odd_lines():
            report.problem(1, "the server's log has lines it doesn't write on a good day:\n" + "\n".join(server.odd_lines()[:5]))
    return report


def check_refusal(program, loaded, entry, name):
    """One request that needs a server of its own."""
    report = Report(name)
    refusals.check_alone(report, entry, program, copy_of(loaded))
    return report


def check_whole(paths):
    """What only a look at every page can tell."""
    report, names = Report("docs"), {p.name for p in paths if p.parent == WORKSPACE / "docs"}
    for name, what in {"server.md": "the settings", "http.md": "the limits", "errors.md": "the error codes"}.items():
        if name not in names:
            report.problem(1, f"there's no {name}, so nobody checked {what}")
    lists = {item.text for p in paths for item in pages.read(p.name, p.read_text()).items if item.kind == "comment" and item.name == "list"}
    for name in sorted(set(facts.word_lists()) - lists):
        report.note(1, f"no page has <!-- list: {name} -->, so nobody compared those words with the source")
    return report


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program", type=Path, help="a server that's built already")
    options.add_argument("--tool", type=Path, help="a hemolith-cli that's built already, for the page about it")
    options.add_argument("--reference", type=Path, default=WORKSPACE, help="a folder with another conformance/ in it, to give the second opinion")
    options.add_argument("pages", nargs="*", type=Path, metavar="PAGE")
    given = options.parse_args()
    paths = [p.resolve() for p in given.pages] or sorted(p for p in (WORKSPACE / "docs").rglob("*.md") if CHECKS not in p.parents or p.name == "backup.md")
    if not paths:
        sys.exit("PROBLEM  there are no pages to check")
    with_refusals = not given.pages or refusals.CODES in paths
    paths = [p for p in paths if p != refusals.CODES]
    entries = refusals.read(refusals.CODES.read_text())
    if any("hemolith setup" in p.read_text() for p in paths):
        need_tested_disk()
    program = given.program or build()
    if not given.program:
        print(f"note     this took a while, so next time say --program {program}", flush=True)
    if not given.tool and any(shell.BUILD_TOOL.search(p.read_text()) for p in paths):
        given.tool = build(entry="hemolith/cli")
        print(f"note     this took a while, so next time say --tool {given.tool}", flush=True)
    shell.Shell.tool = given.tool and given.tool.resolve()
    parts = second.load(given.reference), json.loads((WORKSPACE / "hemolith/conform/codes.json").read_text())
    if not os.environ.get("PRIVATE_WORDS"):
        print("note     PRIVATE_WORDS isn't set, so nobody looked for private names")
    name = lambda p: os.path.relpath(p, WORKSPACE) if WORKSPACE in p.parents else str(p)
    with Real(program, (DATABASE,)) as template, ThreadPoolExecutor(AT_ONCE) as pool:
        loaded = load_sample(program, template) if with_refusals else None
        try:
            jobs = [pool.submit(check_whole, paths)] if not given.pages else []
            jobs += [pool.submit(check_page, p, name(p), program, template, parts, entries) for p in paths]
            if with_refusals:
                jobs.append(pool.submit(check_refusals, program, loaded, entries, name(refusals.CODES)))
                jobs += [pool.submit(check_refusal, program, loaded, entry, name(refusals.CODES)) for entry in entries if refusals.has_own_server(entry)]
            counts, problems = {}, 0
            for report in (job.result() for job in jobs):
                for _, text in sorted(report.notes) + sorted(report.problems):
                    print(text, flush=True)
                problems += len(report.problems)
                for what, n in report.counts.items():
                    counts[what] = counts.get(what, 0) + n
        finally:
            if loaded:
                shutil.rmtree(loaded.folder)
    # A json request for something else than a query, such as making a user, has nothing to compare, so it isn't in here.
    checked = counts.pop("with a second opinion", 0)
    queries = checked + counts.pop("without a second opinion", 0)
    said = [f"{n} {what}" for what, n in counts.items()] + ([f"{checked} of {queries} queries with a second opinion"] if queries else [])
    print(f"{len(paths)} pages, {', '.join(said) or 'nothing to run'}, {problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
