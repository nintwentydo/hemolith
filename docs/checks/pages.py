"""Reads a page of the guide: which blocks it has, in order, and what it says each one gives.

It never skips a block without a word. Whatever it can't place is a problem.
"""

import json
import re
from dataclasses import dataclass, field

COMMENTS = {"data", "to", "not run", "list"}
PATHS = {"/query", "/structure", "/manage"}


@dataclass
class Item:
    """A piece of a page: fence, table, mark, comment, heading or prose."""

    kind: str
    line: int
    text: str = ""
    name: str = ""  # a fence's language, or the word before a comment's colon
    rows: list = field(default_factory=list)  # a table's rows, headings first, as (line, cells)


@dataclass
class Shown:
    """What a page says came back. Anything it doesn't show is None."""

    line: int = 0
    changed: int | None = None
    columns: list | None = None
    rows: list | None = None  # (line, cells). `*No rows.*` is an empty list, and has no columns.
    code: str | None = None
    message: str | None = None
    printed: str | None = None


@dataclass
class Step:
    """One block that has to be run."""

    kind: str  # sql, sh or json
    line: int
    body: str
    shown: Shown | None
    parameters: dict = field(default_factory=dict)  # sql only, each as JSON text
    to: str = ""  # json only


@dataclass
class Page:
    name: str
    text: str
    items: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    not_run: list = field(default_factory=list)  # (line, kind, reason)
    data: list = field(default_factory=list)  # (line, name)
    problems: list = field(default_factory=list)  # (line, what)


def cells(line):
    """The cells of a line of a table. `\\|` is a bar inside a cell."""
    inside = line.strip().removeprefix("|")
    if inside.endswith("|") and not inside.endswith("\\|"):
        inside = inside[:-1]
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", inside)]


def read_mark(text):
    """What a line such as `*2 rows changed.*` says, or None if it isn't one."""
    if text == "*Done.*":
        return Shown(changed=0)
    if text == "*No rows.*":
        return Shown(rows=[])
    found = re.fullmatch(r"\*(\d[\d,]*) (row|rows) changed\.\*", text)
    if found and (found[1] == "1") == (found[2] == "row") and found[1] != "0":
        return Shown(changed=int(found[1].replace(",", "")))
    return None


def read_items(page):
    lines, i = page.text.split("\n"), 0
    in_list = False
    while i < len(lines):
        line, at = lines[i], i + 1
        fence = re.match(r"^( *)(`{3,}|~{3,})(.*)$", line)
        if fence:
            indent, end = len(fence[1]), i + 1
            while end < len(lines) and not re.fullmatch(rf" *{re.escape(fence[2])}[`~]*\s*", lines[end]):
                end += 1
            if end == len(lines):
                page.problems.append((at, "this block has no end"))
            body = "".join(re.sub(rf"^ {{0,{indent}}}", "", x) + "\n" for x in lines[i + 1 : end])
            page.items.append(Item("fence", at, body, fence[3].strip()))
            i = end + 1
            continue
        plain = line.strip()
        if not plain:
            i += 1
            continue
        if plain.startswith("<!--"):
            found = re.fullmatch(r"<!-- ([a-z ]+): (.*\S) -->", plain)
            if found and found[1] in COMMENTS:
                page.items.append(Item("comment", at, found[2], found[1]))
            else:
                page.problems.append((at, f"the check doesn't know this comment: {plain}"))
                while "-->" not in lines[i] and i + 1 < len(lines):
                    i += 1
                page.items.append(Item("comment", i + 1, plain, "unknown"))
            i += 1
            continue
        if plain.startswith("|"):
            table = Item("table", at)
            while i < len(lines) and lines[i].strip().startswith("|"):
                table.rows.append((i + 1, cells(lines[i])))
                i += 1
            if len(table.rows) < 2 or not all(re.fullmatch(r":?-+:?", cell) for cell in table.rows[1][1]):
                page.problems.append((at, "this table has no line of dashes under its headings"))
            else:
                del table.rows[1]
            for n, row in table.rows:
                if len(row) != len(table.rows[0][1]):
                    page.problems.append((n, f"this row has {len(row)} cells, and the table has {len(table.rows[0][1])} columns"))
            page.items.append(table)
            continue
        if re.match(r"#{1,6} ", line):
            page.items.append(Item("heading", at, plain))
            in_list = False
            i += 1
            continue
        if re.search(r"<pre\b", line) or re.match(r"(    |\t)", line) and not in_list:
            page.problems.append((at, "this looks like a block that isn't between ``` marks, so nothing checks it"))
        # Prose goes on until something else starts. Only a list can have indented lines in it.
        start = i
        while i < len(lines) and lines[i].strip() and not re.match(r"^ *(`{3,}|~{3,}|\||<!--)|^#{1,6} ", lines[i]):
            in_list = bool(re.match(r"\s*([-*+]|\d+[.)])\s", lines[i])) or in_list and (lines[i].startswith(" ") or i > start)
            i += 1
        text = "\n".join(x.strip() for x in lines[start:i])
        page.items.append(Item("mark" if read_mark(text) else "prose", at, text))


def find_answer(items, at, wanted):
    """The place of the answer that belongs to what's before `at`. One line that ends in a colon can stand between."""
    if at + 1 < len(items) and items[at].kind == "prose" and items[at].text.endswith(":") and "\n" not in items[at].text and wanted(items[at + 1]):
        return at + 1
    return at if at < len(items) and wanted(items[at]) else None


def is_refusal(item):
    return item.kind == "fence" and item.name == "text" and item.text.startswith("Refused: ")


def read_sql_answer(page, at):
    """What's shown after a sql block, and where the page goes on."""
    items = page.items
    found = find_answer(items, at, lambda x: x.kind in ("mark", "table") or is_refusal(x))
    if found is None:
        return None, at
    item = items[found]
    if item.kind == "fence":
        first, _, message = item.text.partition("\n")
        return Shown(item.line, code=first.removeprefix("Refused: ").strip(), message=message.rstrip("\n")), found + 1
    shown = Shown(item.line)
    if item.kind == "mark":
        mark = read_mark(item.text)
        shown.changed, shown.rows = mark.changed, mark.rows
        if mark.rows is not None:
            return shown, found + 1
        more = find_answer(items, found + 1, lambda x: x.kind == "table" or x.kind == "mark" and x.text == "*No rows.*")
        if more is None:
            return shown, found + 1
        found, item = more, items[more]
        if item.kind == "mark":
            shown.rows = []
            return shown, found + 1
    shown.columns, shown.rows = item.rows[0][1], item.rows[1:]
    if not shown.rows:
        page.problems.append((item.line, "this table has no rows. Write *No rows.* instead"))
    return shown, found + 1


def read_parameters(page, item):
    """The `-- $name = JSON` lines at the top of a block."""
    found, is_top = {}, True
    for n, line in enumerate(item.text.split("\n"), item.line + 1):
        is_top = is_top and (line.startswith("--") or not line.strip())
        if not re.match(r"\s*--\s*\$", line):
            continue
        parts = re.fullmatch(r"-- \$([A-Za-z_][A-Za-z0-9_]*) = (.*\S)\s*", line)
        try:
            if not parts or not is_top:
                raise ValueError("a parameter is a line at the top of the block, such as -- $from = \"Sydney\"")
            json.loads(parts[2])
            if parts[1] in found:
                raise ValueError(f"${parts[1]} is set twice")
            found[parts[1]] = parts[2]
        except ValueError as e:
            page.problems.append((n, f"can't read this parameter: {e}"))
    used = set(re.findall(r"\$([A-Za-z_][A-Za-z0-9_]*)", without_text(item.text)))
    for name in found.keys() - used:
        page.problems.append((item.line, f"the block sets ${name} and never uses it"))
    return found


def without_text(query):
    """A query with its comments gone and its quoted text empty."""
    return re.sub(r"'(?:[^']|'')*'|--[^\n]*", lambda m: "''" if m[0][0] == "'" else " ", query)


def statements(query):
    """The statements of a request, without comments, quoted text or anything in brackets."""
    text, before = without_text(query), None
    while text != before:
        before, text = text, re.sub(r"\([^()]*\)", " ", text)
    return [s.strip().lower() for s in text.split(";") if s.strip()]


def has_any_order(query):
    """Whether the rows of a request's answer can come in any order."""
    last = (statements(query) or [""])[-1]
    return last.startswith("select") and not re.search(r"\border\s+by\b", last)


def read(name, text):
    page = Page(name, text)
    read_items(page)
    items, i = page.items, 0
    said = {}  # the comments that are waiting for their block
    while i < len(items):
        item = items[i]
        i += 1
        if item.kind == "comment" and item.name == "unknown":
            # It could have been meant to say that the block mustn't be run.
            if i < len(items) and items[i].kind == "fence" and items[i].line == item.line + 1:
                page.problems.append((items[i].line, "this block wasn't run, because of the comment above it"))
                i += 1
            continue
        if item.kind == "comment" and item.name in ("to", "not run"):
            if i == len(items) or items[i].kind not in ("fence", "comment") or items[i].line != item.line + 1:
                page.problems.append((item.line, "there's no block on the next line for this comment"))
            else:
                said[item.name] = item.text
            continue
        if item.kind == "comment" and item.name == "data":
            page.data.append((item.line, item.text))
        if item.kind != "fence":
            continue
        reason, to, said = said.get("not run"), said.get("to"), {}
        if reason is not None:
            page.not_run.append((item.line, item.name or "plain", reason))
            continue
        if to is not None and (item.name != "json" or to not in PATHS):
            page.problems.append((item.line, f"<!-- to: {to} --> needs a json block and one of {', '.join(sorted(PATHS))}"))
        if item.name == "sql":
            parameters = read_parameters(page, item)
            shown, i = read_sql_answer(page, i)
            if shown is None:
                page.problems.append((item.line, "there's nothing after this sql block to compare its answer with"))
            page.steps.append(Step("sql", item.line, item.text, shown, parameters))
        elif item.name == "sh":
            found = find_answer(items, i, lambda x: x.kind == "fence" and x.name in ("json", "text"))
            shown = Shown(items[found].line, printed=items[found].text) if found is not None else None
            i = i if found is None else found + 1
            page.steps.append(Step("sh", item.line, item.text, shown))
        elif item.name == "json" and to in PATHS:
            found = find_answer(items, i, lambda x: x.kind == "fence" and x.name == "json")
            if found is None:
                page.problems.append((item.line, "there's no json block after this request with its answer"))
            shown = Shown(items[found].line, printed=items[found].text) if found is not None else None
            i = i if found is None else found + 1
            page.steps.append(Step("json", item.line, item.text, shown, to=to))
        else:
            page.problems.append((item.line, f"nothing checks this {item.name or 'plain'} block. If it can't be run, put <!-- not run: REASON --> on the line above"))
    return page
