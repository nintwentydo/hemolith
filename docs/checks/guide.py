#!/usr/bin/env python3
"""Runs every example in the guide against a real server, and compares each answer with what the page shows.

    python3 docs/checks/guide.py [--program HEMOLITH] [PAGE ...]

Without --program it builds the server. Without a PAGE it checks all of docs/. `docs/checks/example/` shows how a page is written.

Each page gets a server and a database of its own. Its blocks run in order, and what they change stays.

Only two kinds of made-up value can stand in for a real one:

  - PASSWORD, where a password that the server made came back: 32 letters and digits
  - an ID that starts with 019, where any UUIDv7 came back

Each always stands for the same real one on its page, and no other. So if a page shows a new row's ID and uses it later, that works.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

sys.dont_write_bytecode = True
WORKSPACE = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WORKSPACE / "hemolith/program/checks"), str(Path(__file__).resolve().parent)]

import pages  # noqa: E402
from real import Real, build  # noqa: E402

CHECKS = Path(__file__).resolve().parent
UUID7 = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
MADE_ID = r"\b019[0-9a-f]{5}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b"
MADE_PASSWORD = r"\bPASSWORD\b"
A_PASSWORD = r"[A-Za-z0-9]{32}"
AT_ONCE = 4
DATABASE = "shipping"


class Digits(str):
    """A number in an answer, with the digits it came with."""


def read_json(text):
    return json.loads(text, parse_int=Digits, parse_float=Digits)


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
    return str(value)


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

    def fill_in(self, text):
        """A request from the page, with the real values in it. An ID that hasn't come back yet is one the page chose."""
        return re.sub(MADE_ID, lambda m: self.real.setdefault(m[0], m[0]), text)

    def fits(self, shown, got):
        """Whether what came back is what the page shows, and remembers what its made-up values stood for."""
        pattern, names, end = "", [], 0
        for made in re.finditer(f"{MADE_ID}|{MADE_PASSWORD}", shown):
            pattern += re.escape(shown[end : made.start()])
            end = made.end()
            if made[0] == "PASSWORD":
                pattern += A_PASSWORD
            elif made[0] in self.real:
                pattern += re.escape(self.real[made[0]])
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
        return True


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
        found = [] if got.code == shown.code else [(shown.line, f"the code is {got.code}, and the page has {shown.code}")]
        if not made_up.fits(shown.message, got.message):
            found.append((shown.line + 1, "the message is different"))
        return found
    if shown.code:
        return [(shown.line, "it wasn't refused")]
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
        wrong = [name for (name, _), w, h in zip(got.columns, want, have) if not made_up.fits(w, h)]
        if wrong or len(want) != len(have):
            found.append((line, f"this row is different, in {', '.join(wrong) or 'how many cells it has'}"))
    if len(page_rows) != len(real_rows):
        found.append((shown.line, f"it gave {len(real_rows)} rows, and the page shows {len(page_rows)}"))
    return found


class Session:
    """One page, with the server it runs on."""

    def __init__(self, page, report, server, database):
        self.page, self.report, self.server, self.database = page, report, server, database
        self.client, self.made_up = server.client(timeout=60), MadeUp()

    def ask(self, query, parameters=None):
        body = f'{{"database":{json.dumps(self.database)},"query":{json.dumps(query, ensure_ascii=False)}'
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

    def sql(self, step):
        self.report.count("sql blocks")
        got = self.ask(self.made_up.fill_in(step.body), {k: self.made_up.fill_in(v) for k, v in step.parameters.items()})
        shown = step.shown
        if shown is None:
            self.report.problem(step.line, "this is what it gave", None, got.show())
            return
        any_order = got.rows is not None and max(len(shown.rows or []), len(got.rows)) > 1 and pages.has_any_order(step.body)
        if any_order:
            self.report.problem(step.line, "it shows more than one row and has no `order by`, so the rows could come in another order")
        found = differences(shown, got, self.made_up, any_order)
        for line, what in found[:1]:
            others = "".join(f"\n  and on line {n}, {also}" for n, also in found[1:])
            self.report.problem(line, what + others, show_page(shown), got.show())
        if not found and shown.changed is None and got.changed:
            self.report.note(step.line, f"it changed {got.changed} rows too, and the page doesn't say so")

    def run(self):
        for line, name in self.page.data:
            self.load(line, name)
        for step in self.page.steps:
            if step.kind == "sql":
                self.sql(step)
            else:
                self.report.problem(step.line, f"the check can't run {step.kind} blocks yet")


def check_page(path, name, program, template):
    """Everything about one page, on a server of its own."""
    page = pages.read(name, path.read_text())
    report = Report(name)
    for line, what in page.problems:
        report.problem(line, what)
    for line, kind, reason in page.not_run:
        report.note(line, f"this {kind} block isn't run: {reason}")
        report.count("not run")
    if page.steps:
        try:
            run_page(page, report, program, template)
        except (Exception, SystemExit) as e:  # One page that breaks shouldn't hide what the others have to say.
            report.problem(1, f"the check stopped here: {type(e).__name__}: {e}")
    return report


def run_page(page, report, program, template):
    folder = Path(tempfile.mkdtemp(prefix="hemolith-guide-", dir=os.environ.get("CHECK_FOLDER"))).resolve()
    # Where the filesystem can, the copy shares its blocks with the first one, so nothing has to be written again.
    subprocess.run(["cp", "-a", "--reflink=auto", template.data, folder / "data"], check=True)
    with Real(program, there=(folder, template.passwords)) as server:
        server.is_mine = True  # So it removes its folder at the end.
        server.start()
        try:
            Session(page, report, server, DATABASE).run()
        finally:
            if not server.alive():
                report.problem(1, f"the server stopped with {server.process.returncode}. The end of its log:\n{server.log()[-2000:]}")
            elif server.odd_lines():
                report.problem(1, "the server's log has lines it doesn't write on a good day:\n" + "\n".join(server.odd_lines()[:5]))


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program", type=Path, help="a server that's built already")
    options.add_argument("pages", nargs="*", type=Path, metavar="PAGE")
    given = options.parse_args()
    folder = WORKSPACE / "docs"
    paths = [p.resolve() for p in given.pages] or sorted(p for p in folder.rglob("*.md") if CHECKS not in p.parents)
    if not paths:
        sys.exit("PROBLEM  there are no pages to check")
    program = given.program or build()
    with Real(program, (DATABASE,)) as template, ThreadPoolExecutor(AT_ONCE) as pool:
        jobs = [pool.submit(check_page, p, os.path.relpath(p, WORKSPACE) if WORKSPACE in p.parents else str(p), program, template) for p in paths]
        counts, problems = {}, 0
        for report in (job.result() for job in jobs):
            for _, text in sorted(report.notes) + sorted(report.problems):
                print(text, flush=True)
            problems += len(report.problems)
            for what, n in report.counts.items():
                counts[what] = counts.get(what, 0) + n
    said = ", ".join(f"{n} {what}" for what, n in counts.items())
    print(f"{len(paths)} pages, {said or 'nothing to run'}, {problems} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
