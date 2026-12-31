#!/usr/bin/env python3
"""Puts one mistake at a time in a copy of a page, and expects guide.py to notice each one.

    python3 docs/checks/plant_mistakes.py [--program HEMOLITH] [WORD ...]

With a WORD it only plants the mistakes with that in their name.

The pages with examples are the ones in docs/checks/example/. The pages of facts are made here from the source, so they're right until a
mistake goes in. Nothing here depends on how the guide itself is worded.

Some pages are changed in a way that's fine too, and guide.py mustn't complain about those.

A mistake is only noticed if guide.py makes the right complaint about the right line. What it repeats from the page or from an answer
doesn't count, because that could have the same words in it. A mistake that can't be planted is a failure too.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
CHECKS = Path(__file__).resolve().parent
WORKSPACE = CHECKS.parents[1]
sys.path[:0] = [str(CHECKS), str(WORKSPACE / "hemolith/program/checks")]

import facts  # noqa: E402
import guide  # noqa: E402
import refusals  # noqa: E402
import shell  # noqa: E402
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
    at: str = ""  # where it has to say so: at the first line of this text. Without it, that's any line that changed.
    by_reference: bool = False  # whether only the second opinion can notice it


SYDNEY = "| number | name | cost | weight |"
LAST = "| 3 | Brisbane | 700 | 12 |\n"
PERTH = "Nothing leaves Perth:\n"
FROM = '```sql\n-- $from = "Sydney"\n'


def example(query, cell):
    """An example of its own, in front of the one about Perth."""
    return f"```sql\n{query}\n```\n\n| v |\n| --- |\n| {cell} |\n\n{PERTH}"


QUERIES = [
    ("a changed number", "| 3 | Brisbane | 700 | 12 |", "| 3 | Brisbane | 701 | 12 |", r"this row is different, in cost$"),
    ("a value where one is missing", "| 2 | Melbourne | 500 | *missing* |", "| 2 | Melbourne | 500 | 0 |", r"this row is different, in weight$"),
    ("two rows swapped", "| 1 | Melbourne | 500 | 40 |\n| 2 | Melbourne | 500 | *missing* |", "| 2 | Melbourne | 500 | *missing* |\n| 1 | Melbourne | 500 | 40 |", r"this row is different, in number, weight$"),
    ("a missing row", LAST, "", r"it gave 3 rows, and the page shows 2", SYDNEY),
    ("a row too many", LAST, LAST + "| 4 | Brisbane | 700 | 12 |\n", r"it gave 3 rows, and the page shows 4", SYDNEY),
    ("a wrong heading", SYDNEY, "| number | city | cost | weight |", r"the headings are different"),
    ("a changed list", "| [2, 4] | 1600 |", "| [4, 2] | 1600 |", r"this row is different, in shipments$"),
    ("rows where there are none", "*No rows.*", "| number |\n| --- |\n| 1 |", r"it gave 0 rows, and the page shows 1"),
    ("a wrong number of changes", "*1 row changed.*", "*2 rows changed.*", r"it changed 1 rows, and the page says 2"),
    ("a wrong refusal code", "Refused: check_failed", "Refused: needs_value", r"the code is check_failed, and the page has needs_value"),
    ("a changed message", "This breaks a rule of Shipment", "That breaks a rule of Shipment", r"the message is different"),
    ("a refusal that works", "set cost = -1 where", "set cost = 1 where", r"it wasn't refused", "Refused: check_failed"),
    ("a query that's refused", "select number, destination.name", "select numbr, destination.name", r"it was refused", SYDNEY),
    ("a block with no answer", "```\n\n*Done.*\n", "```\n", r"there's nothing after this sql block", "```sql\ncreate table Note"),
    ("a parameter that isn't used", '-- $from = "Sydney"\n', '-- $from = "Sydney"\n-- $to = "Perth"\n', r"the block sets \$to and never uses it", FROM),
    ("no order for many rows", "where origin.name = $from\norder by number\n", "where origin.name = $from\n", r"no `order by`", FROM),
    ("a comment nobody knows", "<!-- data: shipments -->", "<!-- date: shipments -->", r"doesn't know this comment"),
    ("sample data that isn't there", "<!-- data: shipments -->", "<!-- data: parcels -->", r"no sample data called parcels"),
    ("an indented block", PERTH, "    select number from Shipment\n\n" + PERTH, r"looks like a block"),
    ("a block with no language", PERTH, "```\nselect number from Shipment\n```\n\n" + PERTH, r"nothing checks this plain block"),
    ("a block with no end", "This breaks a rule of Shipment, which is check (cost >= 0).\n```", "This breaks a rule of Shipment, which is check (cost >= 0).\n", r"this block has no end", "```text\nRefused"),
    # What nobody ran.
    ("a block in a quote", PERTH, "> ```sql\n> select nope from Whoops\n> ```\n\n" + PERTH, r"a block in a quote isn't checked"),
    ("an indented block in a list", PERTH, "- Example\n\n      select nope from Whoops\n\n" + PERTH, r"looks like a block"),
    ("a block in HTML after a line of words", PERTH, "Example\n<pre>select nope from Whoops</pre>\n\n" + PERTH, r"looks like a block or a table in HTML"),
    # What nobody compared.
    ("a second table", LAST, LAST + f"\n{SYDNEY.replace('name', 'name ')}\n| --- | --- | --- | --- |\n| 1 | Melbourne | 800 | 40 |\n", r"this table isn't the answer to a block"),
    ("no rows after a table", LAST, LAST + "\n*No rows.*\n", r"this answer doesn't belong to a block"),
    ("a number of changes after a table", LAST, LAST + "\n*90 rows changed.*\n", r"this answer doesn't belong to a block"),
    ("a table after no rows", "*No rows.*\n", "*No rows.*\n\n| number |\n| --- |\n| 90 |\n", r"this table isn't the answer to a block"),
    ("a row that doesn't start with a bar", LAST, LAST + "4 | Brisbane | 700 | 12 |\n", r"this line is part of the table above it"),
    ("a line of words right after a table", LAST, LAST + "Those are all.\n", r"this line is part of the table above it"),
    ("another mark after the end of a block", "= $from\norder by number\n```\n", "= $from\norder by number\n```~\n", r"this block takes in the marks on line 17", FROM),
    ("a list in one row with no order", PERTH, example("select list(number from departures) as v from Warehouse where name = 'Sydney'", "[1, 2, 3]"),
     r"a list in here has no `order by` inside its brackets", "", True),
    ("too many dashes", SYDNEY + "\n| ---", SYDNEY + "\n| --- | ---", r"there are dashes for 5 columns, and headings for 4"),
    ("a comma too many", "*3 rows changed.*", "*3, rows changed.*", r"this looks like an answer"),
    ("a skip comment away from its block", PERTH, "<!-- not run: a sketch -->\n<!-- data: shipments -->\n\n" + PERTH, r"there's no block on the next line for this comment"),
    # What a made-up value let through.
    ("PASSWORD for any text", PERTH, example("select 'ABCDEFGHIJKLMNOPQRSTUVWXYZ123456' as v from Shipment where number = 1", "PASSWORD"), r"this row is different, in v$"),
    ("a made-up ID for any text", PERTH, example("select '018b7e00-0000-7000-8000-000000000001' as v from Shipment where number = 1", "019b7e00-0000-7000-8000-000000000011"), r"this row is different, in v$"),
    ("text that looks missing", PERTH, example("select '*missing*' as v from Shipment where number = 1", "*missing*"), r"this row is different, in v$"),
    ("a name twice in JSON", PERTH, example('-- $p = {"json": {"a": 1}}\nselect $p as v from Shipment where number = 1', '{"a": 444, "a": 1}'), r"this row is different, in v$"),
]

ASK = "```sh\nask() {"
APP = '<!-- to: /manage -->\n```json\n{"action"'
LISTS = """<!-- to: /query -->
```json
{"database": "shipping", "query": "select list(number from departures) as v from Warehouse where name = 'Sydney'"}
```

```json
{"columns": [{"name": "v", "type": "list(int)"}], "rows": [[[1, 2, 3]]], "changed": 0, "complete": true}
```

"""
SKIPPED = "<!-- not run: it never ends -->\n```sh\nwhile true; do sleep 1; done\n"

REQUESTS = [
    ("a wrong number in JSON", '"rows": [["019b7e00-0000-7000-8000-0000000000aa", 650]]', '"rows": [["019b7e00-0000-7000-8000-0000000000aa", 651]]', r"the answer is different", "```json\n{\n"),
    ("another row's ID", "| 1 | 019b7e00-0000-7000-8000-0000000000aa |", "| 1 | 019b7e00-0000-7000-8000-0000000000bb |", r"this row is different, in id$"),
    ("a wrong answer from a shell", "There's no database 'shipping' that this login can use.", "There's no database called shipping.", r"it printed something else", '```json\n{"error"'),
    ("a shell command that fails", "ask '{", "false\nask '{", r"this command failed with 1: false", ASK),
    ("a password of nobody's", "'app:PASSWORD'", "'apps:PASSWORD'", r"nothing on it made that user", ASK),
    ("a reason that's left out", "<!-- not run: it never ends -->", "<!-- not run: -->", r"wasn't run, because of the comment on line 84", "```sh\nwhile"),
    ("a comment over two lines", "<!-- not run: it never ends -->", "<!-- not run: it never\nends -->", r"wasn't run, because of the comment on line 85", "```sh\nwhile"),
    ("a misspelt comment and an empty line", SKIPPED, "<!-- not rn: an example -->\n\n```sh\necho ran\n", r"wasn't run, because of the comment on line 84", "```sh\necho ran"),
    ("a misspelt comment under its block", SKIPPED, "```sh\necho ran\n```\n\n<!-- not rn: an example -->\n\n```text\n", r"wasn't run, because of the comment on line 88", "```sh\necho ran"),
    ("a place that isn't there", APP, "<!-- to: /wrong -->\n" + APP, r"<!-- to: /wrong --> needs a json block"),
    ("two places for one request", APP, "<!-- to: /query -->\n" + APP, r"this block has two comments that say <!-- to:", APP),
    ("no order in a JSON request", "select id, cost from Shipment where number = 1", "select id, cost from Shipment", r"no `order by`", '```json\n{"database": "shipping", "query": "select id'),
    ("a list with no order in a JSON request", "That ID can be used", LISTS + "That ID can be used", r"a list in here has no `order by` inside its brackets", "", True),
    ("a block for another shell before one for sh", APP, "```bash\nTRIAL=$(mktemp -d)\n```\n\n" + APP, r"no sh block from here on was run, because the block on line 60 wasn't", ASK),
    ("a sh block that ends with another mark", '"select number from Shipment"}\'\n```\n', '"select number from Shipment"}\'\n```~\n', r"this block takes in the marks on line 74", ASK),
]

STOP = "```sh\nkill $!"
LOOK = "hemolith databases data\n"

SHELL = [
    ("a pipe that fails in the middle", LOOK, "false | " + LOOK, r"this command failed with 1: hemolith databases data  \(the parts of its pipe gave 1, 0\)", STOP),
    ("a function that fails", LOOK, "show() { false; hemolith databases data; }\nshow\n", r"this command failed with 1: false", STOP),
    ("a chain that fails", LOOK, "hemolith databases nowhere && true\n" + LOOK, r"this command failed with 1: hemolith databases nowhere", STOP),
    ("a chain that fails before something else", LOOK, "hemolith databases nowhere && true; " + LOOK, r"none of this block was run: it hides it when the first part of this fails: hemolith databases nowhere", STOP),
    ("a chain that fails inside a function", LOOK, "show() {\n  hemolith databases nowhere && true\n  hemolith databases data\n}\nshow\n", r"none of this block was run: it hides it when", STOP),
    ("waiting for whatever is there", LOOK, "cp -a nothing copy &\nwait\n" + LOOK, r"none of this block was run: `wait` by itself hides it", STOP),
    ("job control", LOOK, "set -m\n" + LOOK, r"none of this block was run: what it starts could go on after the check", STOP),
    ("a block after one that failed", "hemolith create-database data shipping\n", "hemolith create-database data shipping\nfalse\n", r"no sh block from here on was run, because the one on line 5 failed", "```sh\ncurl"),
    ("a variable that only the caller has", LOOK, 'echo "$ONLY_THE_CALLERS" > two\n' + LOOK, r"the shell ended before its block did", STOP),
    ("a chain with quotes over two lines", LOOK, "false 'one\ntwo' &&\ncat <<'END'\nit's\nEND\n" + LOOK, r"this command failed with 1: false 'one", STOP),
    ("a server that never started", LOOK, "hemolith serve nowhere &\n" + LOOK, r"this command failed with 1: hemolith serve nowhere port=\d+  \(in the background\)", STOP),
    ("a block that bash can't read", LOOK, LOOK + "if then\nfi\n", r"none of this block was run: Bash can't read it", STOP),
    ("a port that can't exist", "7654/health", "99999/health", r"there's no port 99999", "```sh\nmkdir"),
    ("port 0", "serve data &\ncurl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/", "serve data port=0 &\ncurl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:0/", r"there's no port 0\.", "```sh\nmkdir"),
    ("PASSWORD for anything a shell prints", LOOK + "```\n\n```text\nshipping\n", "echo ABCDEFGHIJKLMNOPQRSTUVWXYZ123456\n```\n\n```text\nPASSWORD\n", r"it printed something else", "```text\nPASSWORD"),
]


def row(*cells):
    return "| " + " | ".join(cells) + " |\n"


# Changes that leave a page right.
FINE = [
    Mistake("a block that stops at any trouble", "own-server.md", "mkdir -p ~/trial && cd", "set -eu\nmkdir -p ~/trial && cd", ""),
    Mistake("words in quotes that the check would refuse", "own-server.md", LOOK, "echo 'a && b; set -m; wait' > two  # a && b; wait\ncat > two <<END\nwait\nEND\n" + LOOK, ""),
    Mistake("waiting for one thing in the background", "own-server.md", LOOK, "sleep 0.01 &\nwait $!\n" + LOOK, ""),
    Mistake("a list in one row, in order", "queries.md", PERTH, example("select list(number from departures order by number) as v from Warehouse where name = 'Sydney'", "[1, 2, 3]"), ""),
]

SETTINGS = row("Setting", "If you leave it out", "What it is")
LIMITS = row("Limit", "Value", "Name")
IN_TABLE = ["port", "cache_mb", "time_limit_ms", "connections", "host_name"]


ADDRESSES = {"max_body_bytes": "/query", "max_structure_body_bytes": "/structure", "max_manage_body_bytes": "/manage", "hemolith.query.MAX_STRUCTURE_BYTES": "/structure"}


def setting_rows():
    known, amounts = facts.settings(), {"time_limit_ms": "30 seconds", "cache_mb": "64 MB", "port": "`7654`"}
    return "".join(row(f"`{name}`", amounts.get(name) or facts.as_amount(name, known[name]), "x") for name in IN_TABLE)


def limit_rows():
    """The limits that a page has to have."""
    names = [name for name in facts.settings() if facts.LIMIT_SETTING.fullmatch(name)]
    names += [f"hemolith.{p}.{name}" for p in facts.LIMITED for name in facts.constants(p) if re.match("MAX_|MIN_", name) and facts.is_public(p, name)]
    amounts = {"hemolith.access.MAX_NAME_BYTES": "128 bytes", "hemolith.schema.MAX_NAME_BYTES": "63 letters"}
    return "".join(row(f"For `{ADDRESSES[name]}`" if name in ADDRESSES else "x", amounts.get(name) or facts.as_amount(name, *facts.named_values(name).values()), f"`{name}`") for name in names if name not in facts.LEFT_OUT)


def fact_pages():
    """Pages where every fact is right, because they come from the source."""
    server = "# Settings\n\n## Settings\n\n" + SETTINGS + row(*["---"] * 3) + setting_rows()
    server += "\nThese are rarely worth changing: " + ", ".join(f"`{name}`" for name in facts.settings() if name not in IN_TABLE) + ".\n"
    server += f"\n<!-- not run: backup.md tries it -->\n```sh\n{facts.backup()}```\n"
    http = "# Limits\n\n## Limits\n\n" + LIMITS + row(*["---"] * 3) + limit_rows()

    inside = {entry.code for entry in refusals.read(refusals.CODES.read_text()) if "never" in entry.options}
    busy = facts.server_readme().codes_in_source()[2] - facts.SOON_ELSEWHERE
    codes = sorted(set(facts.codes()) - inside - busy - {"check_failed", "too_long", "too_deep"})
    errors = "# Codes\n\n" + row("Code", "What happened") + row("---", "---") + row("`check_failed`", "x") + row("`too_long`, `too_deep`", "x")
    errors += "".join(row(f"`{code}`", "x") for code in codes)
    errors += "\n## Busy\n\n" + row("Code", "What happened") + row("---", "---") + "".join(row(f"`{code}`", "x") for code in sorted(busy))

    words = facts.word_lists()
    page = "# Words and more\n\n<!-- list: reserved-words -->\nNot these: " + ", ".join(f"`{w}`" for w in words["reserved-words"]) + ".\n\n<!-- list: types -->\n"
    page += row("Type", "What it holds") + row("---", "---") + "".join(row(f"`{w}(2)`" if w == "decimal" else f"`{w}`", "x") for w in words["types"])
    page += "\n<!-- list: functions -->\nThese: " + ", ".join(f"`{w}`" for w in words["functions"]) + ".\n\n<!-- list: routes -->\n"
    page += row("Source", "One row for each") + row("---", "---") + "".join(row(f"`{w}(Shipment, 2)`" if w == "paths" else f"`{w}(Shipment)`", "x") for w in words["routes"]) + "\n"
    page += "See [codes](errors.md), [settings](server.md#settings), [this page](#words-and-more) and [the rules](../AGENTS.md). An AI agent can read this too.\n\nThe end.\n"
    return {"server.md": server, "http.md": http, "errors.md": errors, "words.md": page}


FACTS = [
    ("a wrong default", "server.md", "| `port` | `7654` |", "| `port` | `7655` |", r"port starts at something else"),
    ("a wrong time", "server.md", "| `time_limit_ms` | 30 seconds |", "| `time_limit_ms` | 30 minutes |", r"time_limit_ms starts at something else"),
    ("a wrong size", "server.md", "| `cache_mb` | 64 MB |", "| `cache_mb` | 64 KB |", r"cache_mb starts at something else"),
    ("a time in characters", "server.md", "| `time_limit_ms` | 30 seconds |", "| `time_limit_ms` | 30,000 characters |", r"time_limit_ms starts at something else"),
    ("a size in letters", "server.md", "| `cache_mb` | 64 MB |", "| `cache_mb` | 64 letters |", r"cache_mb starts at something else"),
    ("a default for a setting with none", "server.md", "| `host_name` | none |", "| `host_name` | `localhost` |", r"host_name starts at something else"),
    ("the wrong limit for a setting", "server.md", "| `connections` | 200 | x |\n", "| `connections` | 200 | x |\n| `log_mb` | 64 MB | At most 16385. |\n", r"the most that log_mb can be is 16384"),
    ("a limit for a setting left out", "server.md", "| `connections` | 200 | x |\n", "| `connections` | 200 | x |\n| `log_mb` | 64 MB | x |\n", r"the most that log_mb can be is 16384"),
    ("a limit for a setting that has none", "server.md", "| `connections` | 200 | x |\n", "| `connections` | 200 | At most 300. |\n", r"the most that connections can be is not a number"),
    ("a setting left out of the table", "server.md", "| `connections` | 200 | x |\n", "", r"leave out connections", SETTINGS),
    ("a setting left out of the list", "server.md", "`log_mb`, ", "", r"leave out log_mb", SETTINGS),
    ("a setting that isn't there", "server.md", "`log_mb`, ", "`log_mb`, `log_gb`, ", r"no setting called log_gb"),
    ("a setting with a hyphen", "server.md", "`log_mb`, ", "`log_mb`, `extra-setting`, ", r"no setting called extra-setting"),
    ("no table of settings", "server.md", "## Settings", "## The settings", r"one table under ## Settings", "# Settings"),
    ("a table of settings with no rows", "server.md", setting_rows(), "", r"this table has no rows", SETTINGS),
    ("a page that copies only the links", "server.md", "cp -aL data copy", "cp -a data copy", r"the commands for a backup aren't the ones", "# Settings\n\n##"),
    ("a page that doesn't wait for the disk", "server.md", "find copy -exec sync {} + && sync . &&\n", "", r"the commands for a backup aren't the ones", "# Settings\n\n##"),
    ("a wrong limit", "http.md", "| For `/query` | 8 MB | `max_body_bytes` |", "| For `/query` | 9 MB | `max_body_bytes` |", r"max_body_bytes is something else"),
    ("a wrong constant", "http.md", "| x | 10,000 | `hemolith.wire.MAX_PARAMETERS` |", "| x | 1,000 | `hemolith.wire.MAX_PARAMETERS` |", r"MAX_PARAMETERS is something else"),
    ("a limit for another address", "http.md", "| For `/structure` | 16 MB |", "| For `/query` | 16 MB |", r"max_structure_body_bytes is for /structure, and this row says: For `/query`"),
    ("bytes as characters", "http.md", "| 128 bytes |", "| 128 characters |", r"hemolith.access.MAX_NAME_BYTES is something else"),
    ("a limit that isn't there", "http.md", "`hemolith.wire.MAX_PARAMETERS`", "`hemolith.wire.MAX_PARAMS`", r"no setting or constant called hemolith.wire.MAX_PARAMS"),
    ("a name that means two limits", "http.md", "`hemolith.wire.MAX_ROW_BYTES`", "`MAX_ROW_BYTES`", r"name of several constants"),
    ("a setting left out of the limits", "http.md", "| For `/query` | 8 MB | `max_body_bytes` |\n", "", r"the limits leave out max_body_bytes", LIMITS),
    ("a constant left out of the limits", "http.md", "| x | 10,000 | `hemolith.wire.MAX_PARAMETERS` |\n", "", r"the limits leave out hemolith.wire.MAX_PARAMETERS", LIMITS),
    ("a table of limits with no rows", "http.md", limit_rows(), "", r"this table has no rows", LIMITS),
    ("a code left out", "errors.md", "| `check_failed` | x |\n", "", r"leave out check_failed", "# Codes"),
    ("a code left out of a shared cell", "errors.md", "`too_long`, `too_deep`", "`too_deep`", r"leave out too_long", "# Codes"),
    ("a broken disk under Busy", "errors.md", "| `cache_busy` | x |", "| `cache_busy`, `disk_error` | x |", r"disk_error is under Busy, and the source never says that it's worth another try"),
    ("a busy code under another heading", "errors.md", "| `cache_busy` | x |\n", "\n## Broken\n\n| Code | x |\n| --- | --- |\n| `cache_busy` | x |\n", r"cache_busy is worth another try in the source, and it isn't under Busy", "# Codes"),
    ("a code that doesn't exist", "errors.md", "| `check_failed` | x |", "| `check_failed`, `check_broken` | x |", r"nothing in the source has the code check_broken"),
    ("a code that's never sent", "errors.md", "| `check_failed` | x |", "| `check_failed`, `too_many_sessions` | x |", r"too_many_sessions never reaches a client"),
    ("a code with no backticks", "errors.md", "| `check_failed` | x |", "| check_failed | x |", r"this should be codes in backticks"),
    ("codes under another heading", "errors.md", "# Codes\n\n", "# Codes\n\n" + row("Error", "Meaning") + row("---", "---") + row("`no_such_code`", "x") + "\nAnd:\n\n", r"has to start with a column called Code"),
    ("a reserved word left out", "words.md", "`select`, ", "", r"reserved-words isn't the same as the source's: it leaves out select$"),
    ("a word that isn't reserved", "words.md", "`select`, ", "`select`, `limit`, ", r"reserved-words isn't the same as the source's: it also has limit$"),
    ("a reserved word with something after it", "words.md", "`select`, ", "`select!`, ", r"it leaves out select and also has select!$"),
    ("a type left out", "words.md", "| `date` | x |\n", "", r"it leaves out date$", "| Type |"),
    ("a decimal that can't be", "words.md", "`decimal(2)`", "`decimal(700)`", r"a decimal can't have that many places", "| Type |"),
    ("a route with no links", "words.md", "`paths(Shipment, 2)`", "`paths(Shipment, 0)`", r"paths needs a table and a number of links from 1 up", "| Source |"),
    ("a function that isn't there", "words.md", "`avg`", "`avg`, `median`", r"it also has median$"),
    ("a list nobody knows", "words.md", "<!-- list: types -->", "<!-- list: kinds -->", r"no list called kinds"),
    ("a link to a page that isn't there", "words.md", "(errors.md)", "(error.md)", r"leads nowhere: \(error.md\)"),
    ("a link to a heading that isn't there", "words.md", "(server.md#settings)", "(server.md#setting)", r"no heading for this link"),
    ("a link to a heading on the same page", "words.md", "(#words-and-more)", "(#words)", r"no heading for this link"),
    ("a link to a file outside docs", "words.md", "(../AGENTS.md)", "(../AGENT.md)", r"leads nowhere: \(../AGENT.md\)"),
    ("a link in HTML", "words.md", "The end.", "<a href='no-page.md'>Read this</a>", r"leads nowhere: \(no-page.md\)"),
    ("a picture that isn't there", "words.md", "The end.", '<img src="no.png" alt="x">', r"leads nowhere: \(no.png\)"),
    ("a link with a space in it", "words.md", "The end.", "[here](<not there.md>)", r"leads nowhere: \(not there.md\)"),
    ("a link with a title in brackets", "words.md", "The end.", "[here](gone.md (Read it))", r"leads nowhere: \(gone.md\)"),
    ("a link nobody can read", "words.md", "The end.", "[here](not there.md)", r"can't read this link"),
    ("a link to line 0", "words.md", "The end.", "[here](../hemolith/value/error.blood#L0)", r"no such line for this link"),
    ("a person's name", "words.md", "The end.", "Ask George.", r"shouldn't have the word George"),
    ("a person's name in a link's title", "words.md", "The end.", '[Read](errors.md "George")', r"shouldn't have the word George"),
    ("an agent", "words.md", "The end.", "Another agent wrote it.", r"shouldn't have the word agent"),
    ("a slice", "words.md", "The end.", "That's a later slice.", r"shouldn't have the word slice"),
    ("the plans", "words.md", "The end.", "See `.planning/README.md`.", r"shouldn't have the word .planning"),
    ("a private name", "words.md", "The end.", f"It's for {PRIVATE}.", r"one of the PRIVATE_WORDS"),
]

BACKUP = [
    ("a backup with only a link to a database", "cp -aL data copy", "cp -a data copy", r"it printed something else", '```text\n{"status":"up"}\n{"columns"'),
    ("a backup without one of the databases", "cp -aL data copy &&", "cp -aL data copy && rm -r copy/databases/2 &&", r"this command failed with 1|it printed something else", "```text\narchive\n"),
]
MISTAKES = [Mistake(name, page, *rest) for page, some in (("queries.md", QUERIES), ("requests.md", REQUESTS), ("own-server.md", SHELL), ("backup.md", BACKUP)) for name, *rest in some]
MISTAKES += [Mistake(*some) for some in FACTS]


def line_of(text, start):
    return text.count("\n", 0, start) + 1


def plant(text, mistake):
    if text.count(mistake.old) != 1:
        raise SystemExit(f"PROBLEM  can't plant '{mistake.name}', because {mistake.page} has this {text.count(mistake.old)} times:\n{mistake.old}")
    return text.replace(mistake.old, mistake.new)


def lines_of(text, mistake):
    """The lines where guide.py has to notice a mistake. `text` is the page before it."""
    changed = plant(text, mistake)
    if mistake.at:
        if changed.count(mistake.at) != 1:
            raise SystemExit(f"PROBLEM  '{mistake.name}' has to be noticed in a place that {mistake.page} has {changed.count(mistake.at)} times:\n{mistake.at}")
        first = line_of(changed, changed.index(mistake.at))
        return range(first, first + 1)
    start = text.index(mistake.old)
    same = len(os.path.commonprefix([mistake.old, mistake.new]))
    after = len(os.path.commonprefix([mistake.old[same:][::-1], mistake.new[same:][::-1]]))
    return range(line_of(changed, start + same), line_of(changed, start + len(mistake.new) - after) + 1)


def run(script, program, *words, **more):
    """guide.py's exit code and what it said."""
    ran = subprocess.run([sys.executable, script, "--program", program, *map(str, words)], capture_output=True, text=True, env={**os.environ, "PRIVATE_WORDS": PRIVATE, "ONLY_THE_CALLERS": "x", **more})
    return ran.returncode, ran.stdout + ran.stderr


def problems_of(said, path):
    """What guide.py found wrong with one page."""
    return [part for part in re.split(r"^(?=PROBLEM  |note     |\d+ pages, )", said, flags=re.M) if part.startswith(f"PROBLEM  {path}:")]


class Tally:
    def __init__(self):
        self.noticed, self.missed = 0, 0

    def look(self, name, found, notice, said="", lines=None, by_reference=False):
        """The second opinion can notice many of these too. That doesn't count, unless it's what a mistake is there for."""
        found = [text for text in found if (REFERENCE in text) == by_reference]
        # Only what guide.py says itself, on the first line. After that come the page's words and the server's.
        heads = {text: re.match(r"PROBLEM  .*?:(\d+)  (.*)", text) for text in found}
        fits = [text for text, head in heads.items() if re.search(notice, head[2]) and (lines is None or int(head[1]) in lines)]
        self.noticed, self.missed = self.noticed + bool(fits), self.missed + (not fits)
        if fits:
            print(f"noticed  {name}: {fits[0].split(chr(10))[0].split('  ', 2)[2][:150]}")
        else:
            print(f"MISSED   {name}" + (f", which has to be on line {lines[0]}{f' to {lines[-1]}' if len(lines) > 1 else ''}" if lines else "") + f"\n{''.join(found) or said[-1500:] or 'guide.py said nothing about it'}")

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
    for fine in FINE:
        whole[fine.name] = folder / (re.sub(r"\W+", "-", fine.name) + ".md")
        whole[fine.name].write_text(plant(shown[fine.page], fine))
    code, said = run(CHECKS / "guide.py", program, *whole.values(), *paths.values())
    for name, path in whole.items():
        tally.right(name, problems_of(said, path), said)
    for mistake in mistakes:
        tally.look(mistake.name, problems_of(said, paths[mistake.name]), mistake.notice, said, lines_of(shown[mistake.page], mistake), mistake.by_reference)
    if not re.search(rf"^{len(whole) + len(paths)} pages, .*, [1-9]\d* problems$", said, re.M) or code != 1:
        tally.missed += 1
        print(f"WRONG    guide.py didn't finish, or gave {code}:\n{said[-3000:]}")


def on_reference(program, folder, tally):
    """The second opinion has to be able to disagree: here the reference is the one that's wrong."""
    shutil.copytree(WORKSPACE / "conformance", folder / "conformance", ignore=shutil.ignore_patterns("__pycache__"))
    path = folder / "conformance/reference/evaluate.py"
    path.write_text(plant(path.read_text(), Mistake("a reference that adds up wrongly", "evaluate.py", "whole = sum(map(Fraction, known))\n", "whole = sum(map(Fraction, known)) + 1\n", "")))
    code, said = run(CHECKS / "guide.py", program, "--reference", folder, CHECKS / "example/queries.md")
    tally.look("a reference that adds up wrongly", problems_of(said, "docs/checks/example/queries.md"), r"it has \| \[1, 4\] \| 1601 \|", said, by_reference=True)
    # Python takes these for the same, so the second opinion would have too.
    for page, value in (("1", True), ("[1]", [True]), ('{"a": 2, "a": 1}', {"a": 1})):
        got = guide.second_cell("json", value, page)
        tally.look(f"{page} for {got} in the second opinion", [] if got == page else [f"PROBLEM  guide.py:1  {REFERENCE}: {got}"], re.escape(got), by_reference=True)


def on_shell(program, folder, tally):
    """What a page's shell could do to whoever runs the check, and what it says too late."""
    theirs = folder / "theirs"
    theirs.mkdir()
    (theirs / "marker").write_text("The check mustn't touch this.\n")
    page = folder / "cleanup.md"
    page.write_text('# Cleaning up\n\n```sh\nTRIAL=$(mktemp -d)\ncd "$TRIAL\n```\n\n```sh\ncd\nrm -- "$TRIAL/marker"\n```\n')
    code, said = run(CHECKS / "guide.py", program, page, TRIAL=str(theirs))
    tally.look("cleaning up after a block that bash can't read", problems_of(said, page), r"no sh block from here on was run, because the one on line 3 failed", said, [8])
    tally.look("a folder of the caller's", ["PROBLEM  theirs:1  it's still there"] if (theirs / "marker").exists() else [], "still there", "The page removed the caller's file")

    # Something in the background can fail just after its block, so that both come in one piece.
    (folder / "data").mkdir()
    own, shell.PATIENCE = shell.Shell(folder / "data", program, shell.free_port()), 2
    try:
        own.say("printf 'done\\0failed\\t1\\t1\\tcp\\0done\\0' >&9")
        time.sleep(0.2)
        heard = [own.read_until_done(), own.read_until_done()]
    except TimeoutError as e:
        heard = [str(e)]
    finally:
        own.close()
    tally.look("a failure just after a block", [f"PROBLEM  shell.py:1  {heard}"], re.escape("[[], [['failed', '1', '1', 'cp']]]"))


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
        for job, *some in [(on_pages, chosen)] if given.words else [(on_pages, chosen), (on_reference,), (on_shell,), (on_codes,)]:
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
