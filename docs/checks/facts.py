"""Checks what the guide says about settings, limits, error codes, words and links against Hemolith's own source.

Everything comes out of the code, so nothing here has to be changed when a limit or a code does. Two things can't be read from the code:
which codes never reach a client, and which limits a page can leave out. codes.txt says the first and LEFT_OUT here the second, with a
reason for each.
"""

import importlib.util
import os
import re
import subprocess
import sys
from functools import cache
from pathlib import Path
from urllib.parse import unquote

WORKSPACE = Path(__file__).resolve().parents[2]
HEMOLITH = WORKSPACE / "hemolith"

SIZES = {"KB": 1024, "MB": 1024**2, "GB": 1024**3, "byte": 1, "bytes": 1}
TIMES = {"ms": 1, "second": 1000, "seconds": 1000, "minute": 60_000, "minutes": 60_000, "hour": 3_600_000, "hours": 3_600_000}
# In these a letter is always one byte, so a page can give the most bytes as letters.
ONE_BYTE_LETTERS = {"hemolith.schema.MAX_NAME_BYTES", "hemolith.query.MAX_NAME_BYTES"}


class Lost(Exception):
    """The source doesn't look the way this expects. That has to fail, or a check could quietly look at nothing."""


def source(path):
    return (HEMOLITH / path).read_text()


def between(text, start, end="\n}\n"):
    if start not in text:
        raise Lost(f"can't find {start!r}")
    return text.split(start, 1)[1].split(end, 1)[0]


def sources(folder):
    """The files of a package, apart from its tests."""
    found = [p for p in sorted((HEMOLITH / folder).glob("*.blood")) if not p.name.endswith("_tests.blood")]
    if not found:
        raise Lost(f"there's no code in hemolith/{folder}")
    return found


# --- Numbers ---


@cache
def constants(package):
    """Every number that a package gives a name."""
    text = "\n".join(p.read_text() for p in sources(package))
    return dict(re.findall(r"^(?:pub |priv )?const (\w+): \w+ = ([^\n]+)$", text, re.M))


def constant(package, name):
    """The value of one, which can be a product or another constant."""
    written = constants(package).get(name)
    if written is None:
        raise KeyError(f"hemolith.{package}.{name}")
    if re.fullmatch(r"hemolith\.\w+\.\w+", written):
        return constant(*written.split(".")[1:])
    total = 1
    for part in written.split("*"):
        found = re.fullmatch(r"(\d[\d_]*?)(?:_?[iu]\d+)?", part.strip())
        if not found:
            raise Lost(f"can't read hemolith.{package}.{name} = {written}")
        total *= int(found[1].replace("_", ""))
    return total


def field_defaults(path, struct):
    """What each field of a struct starts at, as it's written."""
    return dict(re.findall(r"^\s+pub (\w+): [^=\n]+ = (.+?),?$", between(source(path), f"pub struct {struct} {{"), re.M))


@cache
def settings():
    """Each setting that `hemolith serve` takes, and what it starts at. None means nothing. Times are in ms and sizes in bytes."""
    text = source("program/settings.blood")
    special = between(text, "match name {", "_ => (),")
    plain = between(text, "priv fn set(", "\n}\n")
    server = field_defaults("server/settings.blood", "Settings")
    store = field_defaults("store/store.blood", "Options")
    limits = dict(re.findall(r"(\w+): ([\d_]+)", re.search(r"pub limits: .*Limits \{(.*)\}", source("engine/engine.blood"))[1]))
    found = {name: None for name in re.findall(r'^\s+"(\w+)" => ', special, re.M)}
    for name, body in re.findall(r'^        "(\w+)" => (.*?)(?=^        (?:"|_ |//))', plain, re.M | re.S):
        target = re.search(r"\b(s|o\.database\.store|o\.limits)\.(\w+) = n\b", body)
        if not target:
            raise Lost(f"can't see what the setting {name} changes")
        found[name] = int({"s": server, "o.database.store": store, "o.limits": limits}[target[1]][target[2]].replace("_", ""))
    if len(found) < 30 or found.get("port") != 7654:
        raise Lost(f"found only {len(found)} settings in hemolith/program/settings.blood")
    return found


def most_of(name):
    """The most that a setting can be, if hemolith/program/settings.blood has a number for it."""
    found = re.search(rf"^priv const MOST_{name.upper()}: u64 = ([\d_]+)$", source("program/settings.blood"), re.M)
    return found and int(found[1].replace("_", ""))


def read_amount(text):
    """`64 MB` is (67108864, "size"), `30 seconds` is (30000, "time") and `10,000` is (10000, ""). None if it's nothing like that."""
    found = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(?: ([A-Za-z]+))?", text.strip("`* "))
    if not found:
        return None
    number, unit = int(found[1].replace(",", "")), found[2]
    if unit in SIZES:
        return number * SIZES[unit], "size"
    if unit in TIMES:
        return number * TIMES[unit], "time"
    return (number, unit or "") if unit in (None, "letters", "characters") else None


def amount_fits(name, value, text):
    """Whether a page writes a value the way its setting or constant has it, in units of what Hemolith counts."""
    if value is None:
        return text.strip("`* ") == "none"
    read = read_amount(text)
    if read is None:
        return False
    if name.endswith("_mb") and not read[1]:
        return read[0] * SIZES["MB"] == value  # It's what someone would type.
    wanted = "time" if name.endswith("_ms") else "size" if re.search(r"_(bytes|mb)$|_BYTES$", name) else "characters" if name.endswith("_CHARACTERS") else ""
    return read[0] == value and (read[1] in ("", wanted) or read[1] == "letters" and name in ONE_BYTE_LETTERS)


def as_amount(name, value):
    """A value for people to read, in a problem."""
    if value is None:
        return "none"
    units = {"MB": 1024**2, "KB": 1024, "bytes": 1} if re.search(r"_(bytes|mb)$|_BYTES$", name) else {"minutes": 60_000, "seconds": 1000, "ms": 1} if name.endswith("_ms") else {}
    for unit, size in units.items():
        if value and value % size == 0 and (unit not in ("minutes",) or value > size):
            return f"{value // size:,} {unit}"
    return f"{value:,}"


# --- Error codes ---


def arms(path, start):
    """The code of each kind, from a function that says `.Kind => "code"` for all of them."""
    found = {}
    for kinds, code in re.findall(r'^\s+((?:\.\w+(?:\([^)]*\)| \{ [^}]*\})?(?: \| )?)+) => "(\w+)",$', between(source(path), start), re.M):
        found |= {kind: code for kind in re.findall(r"(?:^|\| )\.(\w+)", kinds)}
    if len(found) < 5:
        raise Lost(f"found only {len(found)} codes in hemolith/{path}")
    return found


def server_readme():
    """hemolith/server/checks/readme.py, which knows how the server, the users and the wire format name their refusals."""
    sys.path.append(str(HEMOLITH / "server/checks"))  # It imports the file beside it.
    spec = importlib.util.spec_from_file_location("server_readme", HEMOLITH / "server/checks/readme.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@cache
def codes():
    """Every code in the source that could be sent, with the packages that have it."""
    found = {}

    def add(where, some):
        for code in some:
            found.setdefault(code, set()).add(where)
    readme = server_readme()
    add("wire, server or access", {code for _, code in readme.codes_in_source()[0]} | readme.FROM_VALUES)
    values = set(arms("value/error.blood", "pub fn Error.code").values())
    add("value", values)  # The list in readme.py is only what somebody thought that a parameter can get.
    if gone := readme.FROM_VALUES - values:
        raise Lost(f"hemolith.value has no {', '.join(sorted(gone))}, and FROM_VALUES in hemolith/server/checks/readme.py does")
    if readme.problems:
        raise Lost("hemolith/server/checks/readme.py doesn't understand the source any more")
    add("engine", re.findall(r'Error\.new\(\.\w+, "(\w+)"', "".join(p.read_text() for p in sources("engine"))))
    add("query", arms("query/errors.blood", "pub fn Code.name").values())
    add("schema", arms("schema/error.blood", "pub fn Error.code").values())
    # What a request runs into. Some of these get another code on the way out.
    words = source("engine/words.blood")
    renamed = dict(re.findall(r'^\s+\.(\w+) => "(\w+)",$', between(words, "priv fn code_of("), re.M))
    wire = dict(re.findall(r'pub fn (\w+)\([^)]*\) -> Error \{\s*(?:let e = )?Error\.new\(\.\w+, "(\w+)"', source("wire/error.blood")))
    for kind, maker in re.findall(r"^\s+\.(\w+) => hemolith\.wire\.(\w+)\(", between(words, "priv fn in_other_words("), re.M):
        renamed[kind] = wire[maker]
    if not {"TimeLimit", "RowLimit", "WriteExpired"} <= set(renamed):
        raise Lost("can't see which codes hemolith/engine/words.blood renames")
    add("run", (renamed.get(kind, code) for kind, code in arms("run/error.blood", "pub fn Error.code").items()))
    # Trouble with the storage goes out with the storage's own code.
    add("run", re.findall(r'\.Storage\("(\w+)"\)', "".join(p.read_text() for p in sources("run"))))
    tables = "".join(p.read_text() for p in sources("tables"))
    add("tables", re.findall(r'\b(?:refused|fault)\("(\w+)"', tables) + re.findall(r'ReadError \{\s*code: "(\w+)"', tables))
    add("tables", re.findall(r'=> "(\w+)",', between(source("tables/tables.blood"), "pub fn Error.code")))
    add("sort", re.findall(r'=> "(\w+)",', between(source("sort/sort.blood"), "pub fn Error.code")))
    for package in ("store", "pages", "log", "cache"):
        add(package, arms(f"{package}/{package}.blood", "pub fn Error.code").values())
    return found


# --- Tables of the guide ---


CODE = r"`([^`]+)`"


def tables_under(page, heading):
    """The tables and paragraphs under a heading, down to the next one like it, or None if there's no such heading."""
    level, inside, found = heading.split(" ")[0], False, None
    for item in page.items:
        if item.kind == "heading":
            if item.text == heading:
                inside, found = True, []
            elif len(item.text.split(" ")[0]) <= len(level):
                inside = False
        elif inside:
            found.append(item)
    return found


def the_table(page, report, heading, columns):
    """The rows of the one table under a heading, as (line, cells), and what comes after it. None if there's no such table."""
    under = tables_under(page, heading)
    tables = [item for item in under or [] if item.kind == "table"]
    if len(tables) != 1:
        report.problem(1, f"there has to be one table under {heading}, and there {'are' if len(tables) > 1 else 'is'} {len(tables) or 'none'}")
        return None, []
    (line, heads), *rows = tables[0].rows
    if [head for head, wanted in zip(heads, columns) if wanted and head != wanted] or len(heads) != len(columns):
        report.problem(line, "the check doesn't know these columns", " | ".join(heads), " | ".join(wanted or "(anything)" for wanted in columns))
        return None, []
    if not rows:
        report.problem(line, "this table has no rows")
    return rows, under[under.index(tables[0]) + 1 :]


def check_settings(page, report):
    known, seen = settings(), {}

    def see(line, name):
        if name not in known:
            report.problem(line, f"there's no setting called {name} in hemolith/program/settings.blood")
        elif name in seen:
            report.problem(line, f"{name} is on line {seen[name]} too")
        seen.setdefault(name, line)
    rows, after = the_table(page, report, "## Settings", ["Setting", "If you leave it out", None])
    if rows is None:
        return
    start = tables_under(page, "## Settings")[0].line
    for line, (cell, default, about) in rows:
        name = re.fullmatch(CODE, cell)
        if not name:
            report.problem(line, f"this should be one setting, in backticks: {cell}")
            continue
        see(line, name[1])
        if name[1] in known and not amount_fits(name[1], known[name[1]], default):
            report.problem(line, f"{name[1]} starts at something else", default, as_amount(name[1], known[name[1]]))
        most, said = most_of(name[1]), re.search(r"\bat most ([\d,]+)", about, re.I)
        if most != (said and int(said[1].replace(",", ""))):
            report.problem(line, f"the most that {name[1]} can be is {most or 'not a number in hemolith/program/settings.blood'}", about)
    rare = [item for item in after if item.kind == "prose" and item.text.startswith("These are rarely worth changing")]
    for item in rare:
        for name in re.findall(CODE, item.text):
            if "/" not in name:  # It's a file.
                see(item.line, name)
    for name in sorted(set(known) - set(seen)):
        report.problem(start, f"the settings leave out {name}, which starts at {as_amount(name, known[name])}")
    report.count("settings", len(seen))


# The packages whose limits someone can run into.
LIMITED = ("wire", "query", "schema", "value", "access")
# The settings that a request can run into. The others with a limit are about how busy the server is.
LIMIT_SETTING = re.compile(r"max_(body|structure_body|manage_body)_bytes|(max_)?time_limit_ms|rows")
SAYS_SO = "the refusal says what the most is"
# The limits that are for one address, which their row has to name. No other row can name one.
ADDRESSES = {"max_body_bytes": "/query", "max_structure_body_bytes": "/structure", "max_manage_body_bytes": "/manage", "hemolith.query.MAX_STRUCTURE_BYTES": "/structure"}
# The limits that the table can leave out, and why.
LEFT_OUT = {
    "hemolith.wire.MAX_LISTED": SAYS_SO,
    "hemolith.wire.MAX_LIST_DEPTH": "past it the server says that it made a mistake itself, so there's nothing to tell a client yet",
    "hemolith.query.MAX_STRUCTURE_TOKENS": "ordinary text reaches MAX_STRUCTURE_BYTES first",
    "hemolith.query.MAX_DEPTH": SAYS_SO,
    "hemolith.query.MAX_NAME_BYTES": "it's hemolith.schema.MAX_NAME_BYTES again",
    "hemolith.query.MAX_DECIMAL_DIGITS": SAYS_SO,
    "hemolith.query.MAX_DECIMAL_PLACES": SAYS_SO,
    "hemolith.query.MAX_FLOAT_BYTES": "no float needs even half of that",
    "hemolith.query.MAX_JSON_DEPTH": SAYS_SO,
    "hemolith.query.MAX_ERROR_TEXT_BYTES": "nothing is refused for it",
    "hemolith.schema.MAX_CHOICE_BYTES": SAYS_SO,
    "hemolith.value.MIN_DATE": "it's what a date can be, and not how much of something",
    "hemolith.value.MAX_DATE": "it's what a date can be, and not how much of something",
    "hemolith.value.MIN_TIMESTAMP": "it's what a timestamp can be, and not how much of something",
    "hemolith.value.MAX_TIMESTAMP": "it's what a timestamp can be, and not how much of something",
    "hemolith.value.MAX_JSON_DEPTH": SAYS_SO,
    "hemolith.value.MAX_SLOTS": "it's hemolith.schema.MAX_SLOTS again",
    "hemolith.value.MAX_PLACES": "it's hemolith.query.MAX_DECIMAL_PLACES again",
}


def named_values(name):
    """Every value that a name in the limits table could mean: {full name: value}."""
    full = re.fullmatch(r"hemolith\.(\w+)\.(\w+)", name)
    if full:
        return {name: constant(full[1], full[2])} if full[2] in constants(full[1]) else {}
    if name in settings():
        return {name: settings()[name]}
    packages = sorted(p.name for p in HEMOLITH.iterdir() if p.is_dir() and any(p.glob("*.blood")))
    return {f"hemolith.{p}.{name}": constant(p, name) for p in packages if name in constants(p)}


def check_limits(page, report):
    rows, _ = the_table(page, report, "## Limits", ["Limit", "Value", "Name"])
    if rows is None:
        return
    seen = {}
    for line, (what, shown, cell) in rows:
        name = re.fullmatch(CODE, cell)
        values = named_values(name[1]) if name else {}
        if not name:
            report.problem(line, f"this should be the name of one setting or constant, in backticks: {cell}")
        elif not values:
            report.problem(line, f"there's no setting or constant called {name[1]}")
        elif len(values) > 1:
            report.problem(line, f"{name[1]} is the name of several constants, so write one in full: {', '.join(f'{n} = {v}' for n, v in values.items())}")
        else:
            (full, value), = values.items()
            if not amount_fits(full, value, shown):
                report.problem(line, f"{name[1]} is something else", shown, as_amount(name[1], value))
            if set(re.findall(r"/\w+", what)) != ({ADDRESSES[full]} if full in ADDRESSES else set()):
                report.problem(line, f"{full} is for {ADDRESSES.get(full, 'every address, or for something else')}, and this row says: {what}")
            if full in seen:
                report.problem(line, f"{full} is on line {seen[full]} too")
            seen.setdefault(full, line)
    public = {f"hemolith.{p}.{name}" for p in LIMITED for name in constants(p) if re.match("MAX_|MIN_", name) and is_public(p, name)}
    if gone := set(LEFT_OUT) - public:
        raise Lost(f"LEFT_OUT in facts.py has limits that aren't in the source: {', '.join(sorted(gone))}")
    for name, reason in LEFT_OUT.items():
        again = re.fullmatch(r"it's hemolith\.(\w+)\.(\w+) again", reason)
        if again and constant(*again.groups()) != constant(*name.split(".")[1:]):
            raise Lost(f"LEFT_OUT in facts.py says of {name} that {reason}, and they're different now")
    start = tables_under(page, "## Limits")[0].line
    for name in sorted((public | set(filter(LIMIT_SETTING.fullmatch, settings()))) - set(LEFT_OUT) - set(seen)):
        report.problem(start, f"the limits leave out {name}. If nobody needs it, LEFT_OUT in facts.py has to say why")
    report.count("limits", len(rows))


@cache
def public_text(package):
    return "\n".join(p.read_text() for p in sources(package))


def is_public(package, name):
    return f"pub const {name}: " in public_text(package)


def codes_on(page, report):
    """{code: line} for every code in the first column of a table with the heading Code."""
    found = {}
    for table in (item for item in page.items if item.kind == "table"):
        if table.rows[0][1][0] != "Code":
            report.problem(table.line, f"every table here has to start with a column called Code, and this one has {table.rows[0][1][0]}, so nobody looked for error codes in it")
            continue
        here = set()
        for line, row in table.rows[1:]:
            if not re.fullmatch(r"`\w+`(?:, `\w+`)*", row[0]):
                report.problem(line, f"this should be codes in backticks, with commas between them: {row[0]}")
            for code in re.findall(r"`(\w+)`", row[0]):
                if code in here:
                    report.problem(line, f"{code} is in this table twice")
                here.add(code)
                found.setdefault(code, line)
    return found


# The source also says that the same request may work soon after these. The page has them with others like them, not under Busy.
SOON_ELSEWHERE = {"database_unavailable", "structure_changed"}


def check_busy(page, report):
    """What's under Busy has to be what gets `Retry-After`. A client gives up on a 503 that comes without it."""
    here = {code: line for table in tables_under(page, "## Busy") or [] if table.kind == "table" for line, row in table.rows[1:] for code in re.findall(r"`(\w+)`", row[0])}
    soon = server_readme().codes_in_source()[2]
    for code in sorted(set(here) - soon):
        report.problem(here[code], f"{code} is under Busy, and the source never says that it's worth another try")
    for code in sorted(soon - set(here) - SOON_ELSEWHERE):
        report.problem(1, f"{code} is worth another try in the source, and it isn't under Busy")
    if gone := SOON_ELSEWHERE - soon:
        raise Lost(f"the source doesn't say any more that {', '.join(sorted(gone))} is worth another try")


def check_codes(page, report, entries):
    """`entries` are from codes.txt, which knows what never reaches a client."""
    check_busy(page, report)
    here, known = codes_on(page, report), codes()
    never = {entry.code: entry.options["never"] for entry in entries if "never" in entry.options}
    mistakes = {entry.code: entry.options["mistake"] for entry in entries if "mistake" in entry.options}
    for code, line in here.items():
        if code not in known:
            report.problem(line, f"nothing in the source has the code {code}")
        elif code in never:
            report.problem(line, f"{code} never reaches a client: {never[code]}")
    for code in sorted(set(known) - set(here) - set(never) - set(mistakes)):
        report.problem(1, f"the error codes leave out {code}, from hemolith's {' and '.join(sorted(known[code]))}")
    left = sorted(set(known) & set(mistakes) - set(here))
    if left:
        report.note(1, f"these codes aren't here, and a client can only get one if Hemolith has a mistake in it: {', '.join(left)}")
    report.count("codes", len(here))


# --- Words ---


def quoted(text):
    return re.findall(r'"(\w+)"', text)


def word_lists():
    """The words that the source itself keeps in a list."""
    names, grammar = source("schema/names.blood"), source("query/grammar_errors.blood")
    found = {
        "reserved-words": quoted(between(names, "const RESERVED: [str; 19] = [", "]")),
        "types": quoted(between(names, "const BUILT_IN_TYPES: [str; 12] = [", "]")),
        "functions": [word.lower() for word in re.findall(r"\.(\w+)", between(grammar, "let known: [Word; 9] = [", "]"))],
        "routes": [word.lower() for word in re.findall(r"\.(\w+)", between(grammar, "let known: [Word; 4] = [", "]"))],
    }
    # Those two are what a refusal suggests. These are what the parser itself takes.
    calls, reads = between(source("query/calls.blood"), "priv fn call("), between(source("query/reads.blood"), "priv fn source(")
    taken = {
        "functions": re.findall(r"\.(\w+)", " ".join(re.findall(r"^ {8}(\.\w.*?) =>", calls, re.M))),
        "routes": re.findall(r"\.(\w+)", re.search(r"kind is ([^)]*)\)", reads)[1]),
    }
    for name, words in taken.items():
        if {word.lower() for word in words} != set(found[name]):
            raise Lost(f"the parser takes other {name} than the ones in a refusal")
    for name, size in {"reserved-words": 19, "types": 12, "functions": 9, "routes": 4}.items():
        if len(set(found[name])) != size:
            raise Lost(f"found {len(set(found[name]))} words in the source for {name}, not {size}")
    return found


def check_lists(page, report):
    """After `<!-- list: types -->`, the first word of each code in the paragraph, or in the first column of the table."""
    for i, item in enumerate(page.items):
        if item.kind != "comment" or item.name != "list":
            continue
        report.count("word lists")
        if item.text not in word_lists():
            report.problem(item.line, f"there's no list called {item.text}. There are {', '.join(word_lists())}")
            continue
        after = page.items[i + 1] if i + 1 < len(page.items) else None
        if after is None or after.kind not in ("prose", "table"):
            report.problem(item.line, "a paragraph or a table has to come right after this")
            continue
        text = after.text if after.kind == "prose" else "\n".join(row[0] for _, row in after.rows[1:])
        here = []
        for code in re.findall(CODE, text):
            word = re.fullmatch(r"(\w+)(?:\((.+)\)| .+)?", code)  # as in `int`, `decimal(2)` or `enum Stage`
            here.append(word[1] if word else code)
            if word and word[1] == "decimal" and not (word[2] and word[2].isdecimal() and int(word[2]) <= constant("query", "MAX_DECIMAL_PLACES")):
                report.problem(after.line, f"a decimal can't have that many places: {code}")
            if word and word[1] == "paths" and not re.fullmatch(r"\w+, [1-9]\d*", word[2] or ""):
                report.problem(after.line, f"paths needs a table and a number of links from 1 up: {code}")
        # The table of types can have two rows for one type, such as an enum with a name and one without.
        if after.kind == "prose" and len(set(here)) < len(here):
            report.problem(after.line, f"these are in the list twice: {', '.join(sorted({w for w in here if here.count(w) > 1}))}")
        wanted = set(word_lists()[item.text])
        if item.text == "types":
            here = [w for w in here if w != "references"]  # It's how a field points at a row, and the source has it apart from the types.
        if set(here) != wanted:
            wrong = [f"{what} {', '.join(sorted(words))}" for what, words in (("leaves out", wanted - set(here)), ("also has", set(here) - wanted)) if words]
            report.problem(after.line, f"the list of {item.text} isn't the same as the source's: it {' and '.join(wrong)}")


# --- Links and words nobody should see ---


TITLE = r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?"""
TO = r"(?:<([^<>\n]*)>|([^()\s<>]*(?:\([^()\s]*\)[^()\s<>]*)*))"
LINK = re.compile(rf"\]\(\s*{TO}{TITLE}\s*\)|^ {{0,3}}\[[^\]]+\]:\s*{TO}{TITLE}\s*$|\b(?:href|src)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.M)
# Everything that begins like a link. If LINK can't read it, that's a problem.
LINK_START = re.compile(r"\]\(|^ {0,3}\[[^\]]+\]:|\b(?:href|src)\s*=", re.M)


def without_code(text, with_inline=False):
    """The same text with nothing in its blocks, so every line keeps its number."""
    kept, fence = [], None
    for line in text.split("\n"):
        mark = re.match(r"^ *(`{3,}|~{3,})(.*)", line)
        if mark and (fence is None or mark[1].startswith(fence) and not mark[2].strip()):
            fence = mark[1] if fence is None else None
            kept.append("")
        else:
            kept.append("" if fence else line)
    text = "\n".join(kept)
    return text if with_inline else re.sub(r"`[^`\n]+`", lambda m: "x" * len(m[0]), text)


@cache
def anchors(path):
    """What a link can have after its #, made the way GitHub does."""
    found = set()
    text = without_code(path.read_text(), with_inline=True)
    for heading in re.findall(r"^ {0,3}#{1,6} +(.*?)(?: +#+)? *$", text, re.M):
        plain = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)
        base = re.sub(r"[^\w\- ]", "", plain.lower()).replace(" ", "-")
        name, n = base, 0
        while name in found:
            n += 1
            name = f"{base}-{n}"
        found.add(name)
    return found | set(re.findall(r'<a\s[^>]*(?:id|name)="([^"]+)"', text))


def is_ignored(path):
    return subprocess.run(["git", "-C", str(WORKSPACE), "check-ignore", "-q", str(path)], capture_output=True).returncode == 0


def check_links(path, text, report):
    """While pages are being written they can be in a folder somewhere else, and then that folder stands for docs/."""
    docs, away = WORKSPACE / "docs", 0
    is_here = WORKSPACE in path.parents
    place = path if is_here else docs / path.name
    plain = without_code(text)
    read = {link.start(): link for link in LINK.finditer(plain)}
    for start in LINK_START.finditer(plain):
        if start.start() not in read:
            report.problem(text.count("\n", 0, start.start()) + 1, "the check can't read this link. Write it as [words](page.md)")
    names = {name.lower() for name in re.findall(r"^ {0,3}\[([^\]]+)\]:", plain, re.M)}
    for use in re.finditer(r"\[([^\[\]]+)\]\[([^\[\]]*)\]", plain):
        if (use[2] or use[1]).lower() not in names:
            report.problem(text.count("\n", 0, use.start()) + 1, f"nothing says where this link goes: {use[0]}")
    for link in read.values():
        target, line = next(part for part in link.groups() if part is not None), text.count("\n", 0, link.start()) + 1
        if re.match(r"(https?|mailto):", target):
            away += 1
            continue
        file, _, anchor = unquote(target).partition("#")
        if not target or re.match(r"[a-z]+:|/", file):
            report.problem(line, f"this link can't work: ({target})")
            continue
        there = Path(os.path.normpath(place.parent / file)) if file else place
        real = path.parent / there.relative_to(docs) if not is_here and there.is_relative_to(docs) else there
        if not there.is_relative_to(WORKSPACE) or not real.exists() or is_ignored(real):
            report.problem(line, f"this link leads nowhere: ({target})")
        elif anchor and real.suffix == ".md" and anchor not in anchors(real):
            report.problem(line, f"{real.name} has no heading for this link: ({target})")
        elif anchor and real.suffix != ".md" and not (re.fullmatch(r"L[1-9]\d*", anchor) and int(anchor[1:]) <= len(real.read_text().splitlines())):
            report.problem(line, f"there's no such line for this link: ({target})")
        report.count("links")
    if away:
        report.count("links to other sites that nobody opened", away)


def check_words(text, report):
    """Words that belong to how Hemolith is made, and not to the guide."""
    whole = text
    # Where a link goes doesn't count, because a file can be called AGENTS.md. Its title does.
    for link in LINK.finditer(without_code(text)):
        start, end = next(link.span(n) for n in range(1, len(link.groups()) + 1) if link[n] is not None)
        text = text[:start] + " " * (end - start) + text[end:]
    text = re.sub(r"https?://\S+", lambda m: " " * len(m[0]), text)
    for m in re.finditer(r"\bGeorge\b|\bagents?\b|\bslices?\b|\.planning\b", text, re.I):
        start = text.rfind("\n\n", 0, m.start()) + 1
        paragraph = text[start : (text + "\n\n").index("\n\n", m.start())]
        if m[0].lower().startswith("agent") and (re.search(r"\bAI\b", paragraph) or text[: m.start()].lower().endswith("user-")):
            continue
        report.problem(text.count("\n", 0, m.start()) + 1, f"the guide shouldn't have the word {m[0]}")
    private = os.environ.get("PRIVATE_WORDS")
    if private:
        for m in re.finditer(private, whole, re.I):
            if not m[0]:
                raise ValueError("PRIVATE_WORDS fits everything. Give it as words with | between them")
            # What it was stays out of the output, because a public log could have it.
            report.problem(whole.count("\n", 0, m.start()) + 1, "this line has one of the PRIVATE_WORDS")


def backup():
    """The commands for a backup that example/backup.md tries, from the copy to starting a server on it."""
    return re.search(r"^```sh\n(cp .*?)^```$", (Path(__file__).parent / "example/backup.md").read_text(), re.M | re.S)[1]


def check_backup(page, report):
    if f"```sh\n{backup()}```\n" not in page.text:
        report.problem(1, f"the commands for a backup aren't the ones that docs/checks/example/backup.md tries:\n{backup()}")


def check(path, page, report, entries):
    """Everything about one page that doesn't need a server."""
    checks = {"server.md": lambda: (check_settings(page, report), check_backup(page, report)), "http.md": lambda: check_limits(page, report), "errors.md": lambda: check_codes(page, report, entries)}
    if path.name in checks:
        checks[path.name]()
    check_lists(page, report)
    check_links(path, page.text, report)
    check_words(page.text, report)


if __name__ == "__main__":
    sys.exit("PROBLEM  facts.py checks nothing by itself. Run docs/checks/guide.py, which uses it.")
