#!/usr/bin/env python3
"""Puts one mistake at a time in a copy of a page, and expects guide.py to notice each one.

    python3 docs/checks/plant_mistakes.py [--program HEMOLITH] [WORD ...]

With a WORD it only plants the mistakes with that in their name.

The pages with examples are the ones in docs/checks/example/. The pages of facts are made here from the source, so they're right until a
mistake goes in. Nothing here depends on how the guide itself is worded. A mistake that can't be planted is a failure too, and so is one
that guide.py only notices for another reason than the right one.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
CHECKS = Path(__file__).resolve().parent
WORKSPACE = CHECKS.parents[1]
sys.path[:0] = [str(CHECKS), str(WORKSPACE / "hemolith/program/checks")]

import facts  # noqa: E402
import refusals  # noqa: E402
from real import build  # noqa: E402

PRIVATE = "a-private-name"
REFERENCE = "the reference in conformance/ disagrees"


@dataclass
class Mistake:
    name: str
    page: str
    old: str  # it has to be there exactly once
    new: str
    notice: str  # a pattern for what guide.py has to say


QUERIES = [
    ("a changed number", "| 3 | Brisbane | 700 | 12 |", "| 3 | Brisbane | 701 | 12 |", r"\| 3 \| Brisbane \| 700"),
    ("a value where one is missing", "| 2 | Melbourne | 500 | *missing* |", "| 2 | Melbourne | 500 | 0 |", r"\*missing\*"),
    ("two rows swapped", "| 1 | Melbourne | 500 | 40 |\n| 2 | Melbourne | 500 | *missing* |", "| 2 | Melbourne | 500 | *missing* |\n| 1 | Melbourne | 500 | 40 |", r"another order|\| 1 \| Melbourne"),
    ("a missing row", "| 3 | Brisbane | 700 | 12 |\n", "", r"what came back:\n(.*\n)*.*\| 3 \| Brisbane"),
    ("a row too many", "| 3 | Brisbane | 700 | 12 |\n", "| 3 | Brisbane | 700 | 12 |\n| 4 | Brisbane | 700 | 12 |\n", r"\| 4 \| Brisbane"),
    ("a wrong heading", "| number | name | cost | weight |", "| number | city | cost | weight |", r"city"),
    ("a changed list", "| [2, 4] | 1600 |", "| [4, 2] | 1600 |", r"\[4, ?2\]"),
    ("rows where there are none", "*No rows.*", "| number |\n| --- |\n| 1 |", r"No rows"),
    ("a wrong number of changes", "*1 row changed.*", "*2 rows changed.*", r"2 rows changed"),
    ("a wrong refusal code", "Refused: check_failed", "Refused: needs_value", r"check_failed"),
    ("a changed message", "This breaks a rule of Shipment", "That breaks a rule of Shipment", r"This breaks a rule"),
    ("a refusal that works", "set cost = -1 where", "set cost = 1 where", r"1 row changed"),
    ("a query that's refused", "select number, destination.name", "select numbr, destination.name", r"unknown_field"),
    ("a block with no answer", "```\n\n*Done.*\n", "```\n", r"this is what it gave|no answer"),
    ("a parameter that isn't used", '-- $from = "Sydney"\n', '-- $from = "Sydney"\n-- $to = "Perth"\n', r"\$to\b"),
    ("no order for many rows", "where origin.name = $from\norder by number\n", "where origin.name = $from\n", r"no `order by`"),
    ("a comment nobody knows", "<!-- data: shipments -->", "<!-- date: shipments -->", r"doesn't know this comment"),
    ("sample data that isn't there", "<!-- data: shipments -->", "<!-- data: parcels -->", r"no sample data called parcels"),
    ("an indented block", "Nothing leaves Perth:\n", "    select number from Shipment\n\nNothing leaves Perth:\n", r"looks like a block"),
    ("a block with no language", "Nothing leaves Perth:\n", "```\nselect number from Shipment\n```\n\nNothing leaves Perth:\n", r"nothing checks this plain block"),
    ("a block with no end", "This breaks a rule of Shipment, which is check (cost >= 0).\n```", "This breaks a rule of Shipment, which is check (cost >= 0).\n", r"has no end"),
]

REQUESTS = [
    ("a wrong number in JSON", '"rows": [["019b7e00-0000-7000-8000-0000000000aa", 650]]', '"rows": [["019b7e00-0000-7000-8000-0000000000aa", 651]]', r"650"),
    ("another row's ID", "| 1 | 019b7e00-0000-7000-8000-0000000000aa |", "| 1 | 019b7e00-0000-7000-8000-0000000000bb |", r"line|came back|same"),
    ("a wrong answer from a shell", "There's no database 'shipping' that this login can use.", "There's no database called shipping.", r"no database 'shipping'"),
    ("a shell command that fails", "ask '{", "false\nask '{", r"this command failed with 1: false"),
    ("a password of nobody's", "'app:PASSWORD'", "'apps:PASSWORD'", r"nothing on it made that user"),
    ("a reason that's left out", "<!-- not run: it never ends -->", "<!-- not run: -->", r"wasn't run, because of the comment above it"),
    ("a comment over two lines", "<!-- not run: it never ends -->", "<!-- not run: it never\nends -->", r"wasn't run, because of the comment above it"),
]

FACTS = [
    ("a wrong default", "server.md", "| `port` | `7654` |", "| `port` | `7655` |", r"port starts at something else"),
    ("a wrong time", "server.md", "| `time_limit_ms` | 30 seconds |", "| `time_limit_ms` | 30 minutes |", r"time_limit_ms starts at something else"),
    ("a wrong size", "server.md", "| `cache_mb` | 64 MB |", "| `cache_mb` | 64 KB |", r"cache_mb starts at something else"),
    ("a default for a setting with none", "server.md", "| `host_name` | none |", "| `host_name` | `localhost` |", r"host_name starts at something else"),
    ("a setting left out of the table", "server.md", "| `connections` | 200 | x |\n", "", r"leave out connections"),
    ("a setting left out of the list", "server.md", "`log_mb`, ", "", r"leave out log_mb"),
    ("a setting that isn't there", "server.md", "`log_mb`, ", "`log_mb`, `log_gb`, ", r"no setting called log_gb"),
    ("no table of settings", "server.md", "## Settings", "## The settings", r"one table under ## Settings"),
    ("a wrong limit", "http.md", "| x | 8 MB | `max_body_bytes` |", "| x | 9 MB | `max_body_bytes` |", r"max_body_bytes is something else"),
    ("a wrong constant", "http.md", "| x | 10,000 | `hemolith.wire.MAX_PARAMETERS` |", "| x | 1,000 | `hemolith.wire.MAX_PARAMETERS` |", r"MAX_PARAMETERS is something else"),
    ("a limit that isn't there", "http.md", "`hemolith.wire.MAX_PARAMETERS`", "`hemolith.wire.MAX_PARAMS`", r"no setting or constant called hemolith.wire.MAX_PARAMS"),
    ("a name that means two limits", "http.md", "`hemolith.wire.MAX_ROW_BYTES`", "`MAX_ROW_BYTES`", r"name of several constants"),
    ("a code left out", "errors.md", "| `check_failed` | x |\n", "", r"leave out check_failed"),
    ("a code left out of a shared cell", "errors.md", "`too_busy`, `too_deep`", "`too_deep`", r"leave out too_busy"),
    ("a code that doesn't exist", "errors.md", "| `check_failed` | x |", "| `check_failed`, `check_broken` | x |", r"nothing in the source has the code check_broken"),
    ("a code that's never sent", "errors.md", "| `check_failed` | x |", "| `check_failed`, `too_many_sessions` | x |", r"too_many_sessions never reaches a client"),
    ("a code with no backticks", "errors.md", "| `check_failed` | x |", "| check_failed | x |", r"leave out check_failed"),
    ("a reserved word left out", "words.md", "`select`, ", "", r"leaves out: select"),
    ("a word that isn't reserved", "words.md", "`select`, ", "`select`, `limit`, ", r"also has: limit"),
    ("a type left out", "words.md", "| `date` | x |\n", "", r"leaves out: date"),
    ("a function that isn't there", "words.md", "`avg`", "`avg`, `median`", r"also has: median"),
    ("a list nobody knows", "words.md", "<!-- list: types -->", "<!-- list: kinds -->", r"no list called kinds"),
    ("a link to a page that isn't there", "words.md", "(errors.md)", "(error.md)", r"leads nowhere: \(error.md\)"),
    ("a link to a heading that isn't there", "words.md", "(server.md#settings)", "(server.md#setting)", r"no heading for this link"),
    ("a link to a heading on the same page", "words.md", "(#words-and-more)", "(#words)", r"no heading for this link"),
    ("a link to a file outside docs", "words.md", "(../AGENTS.md)", "(../AGENT.md)", r"leads nowhere: \(../AGENT.md\)"),
    ("a person's name", "words.md", "The end.", "Ask George.", r"shouldn't have the word George"),
    ("an agent", "words.md", "The end.", "Another agent wrote it.", r"shouldn't have the word agent"),
    ("a slice", "words.md", "The end.", "That's a later slice.", r"shouldn't have the word slice"),
    ("the plans", "words.md", "The end.", "See `.planning/README.md`.", r"shouldn't have the word .planning"),
    ("a private name", "words.md", "The end.", f"It's for {PRIVATE}.", r"one of the PRIVATE_WORDS"),
]

MISTAKES = [Mistake(name, page, *rest) for page, some in (("queries.md", QUERIES), ("requests.md", REQUESTS)) for name, *rest in some] + [Mistake(*some) for some in FACTS]


def row(*cells):
    return "| " + " | ".join(cells) + " |\n"


def fact_pages():
    """Pages where every fact is right, because they come from the source."""
    settings = facts.settings()
    amounts = {"time_limit_ms": "30 seconds", "cache_mb": "64 MB", "port": "`7654`"}
    in_table = ["port", "cache_mb", "time_limit_ms", "connections", "host_name"]
    server = "# Settings\n\n## Settings\n\n" + row("Setting", "If you leave it out", "What it is") + row(*["---"] * 3)
    server += "".join(row(f"`{name}`", amounts.get(name) or facts.as_amount(name, settings[name]), "x") for name in in_table)
    server += "\nThese are rarely worth changing: " + ", ".join(f"`{name}`" for name in settings if name not in in_table) + ".\n"

    http = "# Limits\n\n## Limits\n\n" + row("Limit", "Value", "Name") + row(*["---"] * 3)
    http += row("x", "8 MB", "`max_body_bytes`") + row("x", "10,000", "`hemolith.wire.MAX_PARAMETERS`") + row("x", "8 MB", "`hemolith.wire.MAX_ROW_BYTES`")

    inside = {entry.code for entry in refusals.read(refusals.CODES.read_text()) if "never" in entry.options}
    codes = sorted(set(facts.codes()) - inside - {"check_failed", "too_busy", "too_deep"})
    errors = "# Codes\n\n" + row("Code", "What happened") + row("---", "---") + row("`check_failed`", "x") + row("`too_busy`, `too_deep`", "x")
    errors += "".join(row(f"`{code}`", "x") for code in codes)

    words = facts.word_lists()
    page = "# Words and more\n\n<!-- list: reserved-words -->\nNot these: " + ", ".join(f"`{w}`" for w in words["reserved-words"]) + ".\n\n<!-- list: types -->\n"
    page += row("Type", "What it holds") + row("---", "---") + "".join(row(f"`{w}(2)`" if w == "decimal" else f"`{w}`", "x") for w in words["types"])
    page += "\n<!-- list: functions -->\nThese: " + ", ".join(f"`{w}`" for w in words["functions"]) + ".\n\n"
    page += "See [codes](errors.md), [settings](server.md#settings), [this page](#words-and-more) and [the rules](../AGENTS.md). An AI agent can read this too.\n\nThe end.\n"
    return {"server.md": server, "http.md": http, "errors.md": errors, "words.md": page}


def plant(text, mistake):
    if text.count(mistake.old) != 1:
        raise SystemExit(f"PROBLEM  can't plant '{mistake.name}', because {mistake.page} has this {text.count(mistake.old)} times:\n{mistake.old}")
    return text.replace(mistake.old, mistake.new)


def run(script, program, *words):
    """guide.py's exit code and what it said."""
    ran = subprocess.run([sys.executable, script, "--program", program, *map(str, words)], capture_output=True, text=True, env={**os.environ, "PRIVATE_WORDS": PRIVATE})
    return ran.returncode, ran.stdout + ran.stderr


def problems_of(said, path):
    """What guide.py found wrong with one page."""
    return [part for part in re.split(r"^(?=PROBLEM  |note     |\d+ pages, )", said, flags=re.M) if part.startswith(f"PROBLEM  {path}:")]


class Tally:
    def __init__(self):
        self.noticed, self.missed = 0, 0

    def look(self, name, found, notice, said="", by_reference=False):
        """The second opinion can notice many of these too. That doesn't count, unless it's what a mistake is there for."""
        found = [text for text in found if (REFERENCE in text) == by_reference]
        fits = [text for text in found if re.search(notice, text)]
        self.noticed, self.missed = self.noticed + bool(fits), self.missed + (not fits)
        if fits:
            print(f"noticed  {name}: {fits[0].split(chr(10))[0].split('  ', 2)[2][:150]}")
        else:
            print(f"MISSED   {name}\n{''.join(found) or said[-1500:] or 'guide.py said nothing about it'}")

    def right(self, name, found, said):
        """A page with no mistake in it mustn't have a problem, or the others prove nothing."""
        self.missed += bool(found)
        print(f"{'WRONG   ' if found else 'right   '} {name}" + ("\n" + "".join(found) if found else ""))


def on_pages(program, folder, mistakes, tally):
    """One run of guide.py over a page for each mistake, and every page as it was."""
    shown = {p.name: p.read_text() for p in (CHECKS / "example").glob("*.md")}
    shown |= fact_pages()
    paths, whole = {}, {}
    for mistake in [None, *mistakes]:
        own = folder / (re.sub(r"\W+", "-", mistake.name) if mistake else "right")
        own.mkdir()
        for name, text in shown.items():
            (own / name).write_text(plant(text, mistake) if mistake and name == mistake.page else text)
        if mistake:
            paths[mistake.name] = own / mistake.page
        else:
            whole = {name: own / name for name in shown}
    code, said = run(CHECKS / "guide.py", program, *whole.values(), *paths.values())
    for name, path in whole.items():
        tally.right(name, problems_of(said, path), said)
    for mistake in mistakes:
        tally.look(mistake.name, problems_of(said, paths[mistake.name]), mistake.notice, said)
    if not re.search(rf"^{len(whole) + len(paths)} pages, .*, [1-9]\d* problems$", said, re.M) or code != 1:
        tally.missed += 1
        print(f"WRONG    guide.py didn't finish, or gave {code}:\n{said[-3000:]}")


def on_reference(program, folder, tally):
    """The second opinion has to be able to disagree: here the reference is the one that's wrong."""
    shutil.copytree(WORKSPACE / "conformance", folder / "conformance", ignore=shutil.ignore_patterns("__pycache__"))
    path = folder / "conformance/reference/evaluate.py"
    path.write_text(plant(path.read_text(), Mistake("a reference that adds up wrongly", "evaluate.py", "whole = sum(map(Fraction, known))\n", "whole = sum(map(Fraction, known)) + 1\n", "")))
    code, said = run(CHECKS / "guide.py", program, "--reference", folder, CHECKS / "example/queries.md")
    tally.look("a reference that adds up wrongly", problems_of(said, "docs/checks/example/queries.md"), r"1601", said, by_reference=True)


def on_codes(program, folder, tally):
    """Mistakes in codes.txt, and a guide with hardly any pages. The rest of codes.txt is sent too, so this is the slow one."""
    shutil.copytree(CHECKS, folder / "docs/checks", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("hemolith", "conformance"):
        (folder / name).symlink_to(WORKSPACE / name)
    (folder / "docs/words.md").write_text("# Words\n")
    path = folder / "docs/checks/codes.txt"
    text = path.read_text()
    for old, new in (("--- unique_clash\ninsert into Warehouse set name = 'Sydney'", "--- unique_clash\ninsert into Warehouse set name = 'Darwin'"),
                     ("--- missing_where\ndelete from Shipment\n", ""),
                     ("--- null_comparison\n", "--- null_compared\n")):
        text = plant(text, Mistake("a mistake in codes.txt", "codes.txt", old, new, ""))
    path.write_text(text)
    code, said = run(folder / "docs/checks/guide.py", program)
    here = problems_of(said, "docs/checks/codes.txt")
    tally.look("a request that doesn't get its code", here, r"this got ok, and it's there for unique_clash", said)
    tally.look("a code with no request", here, r"missing_where is in the source, and has neither", said)
    tally.look("a request for a code that doesn't exist", here, r"nothing in the source has the code null_compared", said)
    for name in ("server.md", "http.md", "errors.md"):
        tally.look(f"a guide with no {name}", problems_of(said, "docs"), rf"there's no {re.escape(name)}", said)


def main():
    options = argparse.ArgumentParser()
    options.add_argument("--program", type=Path, help="a server that's built already")
    options.add_argument("words", nargs="*", metavar="WORD")
    given = options.parse_args()
    program = (given.program or build()).resolve()
    chosen = [m for m in MISTAKES if not given.words or any(word in m.name for word in given.words)]
    if not chosen:
        sys.exit(f"PROBLEM  no mistake has {' or '.join(given.words)} in its name")
    with tempfile.TemporaryDirectory(prefix="hemolith-plant-", dir=os.environ.get("CHECK_FOLDER")) as folder, ThreadPoolExecutor(2) as pool:
        jobs, tallies = [], []
        for job, *some in [(on_pages, chosen)] if given.words else [(on_pages, chosen), (on_reference,), (on_codes,)]:
            own = Path(folder).resolve() / job.__name__
            own.mkdir()
            tallies.append(Tally())
            jobs.append(pool.submit(job, program, own, *some, tallies[-1]))
        for job in jobs:
            job.result()
    noticed, missed = sum(t.noticed for t in tallies), sum(t.missed for t in tallies)
    print(f"{noticed} mistakes noticed, {missed} missed")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
