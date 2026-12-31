"""A program under test that tells one kind of lie, so the tests can see the runner notice."""
import json
import sys
import time
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from conformance.reference.serve import Server  # noqa: E402

sys.setrecursionlimit(50_000)


def change_rows(change):
    def lie(line, reply):
        if reply.get("rows"):
            reply["rows"] = change(reply["rows"])
        return reply
    return lie


def cells(change):
    def swap(value):
        return [swap(v) for v in value] if isinstance(value, list) else change(value)
    return change_rows(swap)


def in_dump(change):
    def lie(line, reply):
        if "tables" in reply and lie.asked:
            change(reply["tables"])
        lie.asked = "ask" in line
        return reply
    lie.asked = False
    return lie


def dearer(tables):
    tables["Parcel"][2]["cost"] += 1


def drop_repeats(rows):
    return [row for i, row in enumerate(rows) if row not in rows[:i]]


def columns(change):
    def lie(line, reply):
        if "columns" in reply:
            reply["columns"] = [change(name, kind) for name, kind in reply["columns"]]
        return reply
    return lie


def edit(key, change):
    def lie(line, reply):
        if key in reply:
            reply[key] = change(reply[key])
        return reply
    return lie


def when_asked(act):
    def lie(line, reply):
        return act(reply) if "ask" in line else reply
    return lie


def crash(reply):
    print("the crash says why", file=sys.stderr)
    sys.exit(3)


def hang(reply):
    time.sleep(3600)


def say_twice(reply):
    print(json.dumps(reply), flush=True)
    return reply


def when(key, change):
    def lie(line, reply):
        return {**reply, **change} if key in line else reply
    return lie


def without_points(value):
    """0.0 as 0, which format.md allows for a float."""
    if isinstance(value, dict):
        return {k: without_points(v) for k, v in value.items()}
    if isinstance(value, list):
        return [without_points(v) for v in value]
    return int(Decimal(repr(value))) if isinstance(value, float) and value.is_integer() else value


TRUE = {
    "nothing": lambda line, reply: reply,
    "no-points": lambda line, reply: without_points(reply),
}
def deep(levels):
    value = 1
    for _ in range(levels):
        value = [value]
    return value


LIES = {
    "backwards": change_rows(lambda rows: rows[::-1]),
    "drop-a-repeat": change_rows(drop_repeats),
    "drop-the-last-row": change_rows(lambda rows: rows[:-1]),
    "add-a-row": change_rows(lambda rows: rows + rows[-1:]),
    "null-for-zero": cells(lambda v: None if v == 0 and v is not False else v),
    "zero-for-null": cells(lambda v: 0 if v is None else v),
    "one-for-true": cells(lambda v: int(v) if isinstance(v, bool) else v),
    "text-for-numbers": cells(lambda v: str(v) if type(v) is int else v),
    "fractions-for-ints": cells(lambda v: float(v) if type(v) is int else v),
    "lose-decimal-places": cells(lambda v: v.rstrip("0").rstrip(".") if isinstance(v, str) and "." in v else v),
    "bare-value-for-a-list": change_rows(lambda rows: [[c[0] if isinstance(c, list) and c else c for c in r] for r in rows]),
    "rename-a-column": columns(lambda name, kind: [name.upper(), kind]),
    "wrong-type": columns(lambda name, kind: [name, "text"]),
    "wrong-code": edit("error", lambda e: {**e, "code": "syntax"}),
    "unknown-code": edit("error", lambda e: {**e, "code": " "}),
    "message-in-pieces": edit("error", lambda e: {**e, "message": {"cost": False}}),
    "vague-message": edit("error", lambda e: {**e, "message": "No."}),
    "wrong-blockers": edit("error", lambda e: {**e, "blockers": []}),
    "wrong-count": edit("changed", lambda n: n + 1),
    "another-row-changes": in_dump(dearer),
    "a-row-goes": in_dump(lambda tables: tables["Scan"].pop()),
    "a-table-goes": in_dump(lambda tables: tables.pop("Scan")),
    "a-new-id-is-random": in_dump(lambda tables: [r.update(id=r["id"][:14] + "4" + r["id"][15:]) for r in tables["Parcel"]
                                                  if not r["id"].startswith("019b0000-0000-7")]),
    "a-field-goes": in_dump(lambda tables: [r.pop("weight") for r in tables["Parcel"]]),
    "fractions-in-a-dump": in_dump(lambda tables: [r.update({k: float(v)}) for rows in tables.values() for r in rows
                                                   for k, v in r.items() if type(v) is int]),
    "a-table-appears": in_dump(lambda tables: tables.update(Extra=[])),
    "nothing-is-saved": None,
    "crash": when_asked(crash),
    "hang": when_asked(hang),
    "skip-a-line": when_asked(lambda reply: None),
    "say-it-twice": when_asked(say_twice),
    "one-line-too-many": lambda line, reply: say_twice(reply) if "dump" in line else reply,
    "nested-too-deep": when_asked(lambda reply: {**reply, "columns": deep(7000)}),
    "not-json": when_asked(lambda reply: "sorry"),
    "not-built": when_asked(lambda reply: {"error": {"code": "not_built"}}),
    "says-more": when_asked(lambda reply: {**reply, "partial": True}),
    "rows-after-a-change": when_asked(lambda reply: reply if {"columns", "error"} & set(reply) else {**reply, "rows": []}),
    "warns": when_asked(lambda reply: {**reply, "warnings": []}),
    "null-error": when_asked(lambda reply: {**reply, "error": None}),
    "ok-is-one": when("open", {"ok": 1}),
    "opens-and-says-more": when("open", {"partial": True}),
    "dumps-and-says-more": when("dump", {"partial": True}),
    "half-a-character": when_asked(lambda reply: {**reply, "\ud800": 1}),
    "half-a-character-in-a-row": change_rows(lambda rows: [["\ud800"] * len(row) for row in rows]),
    "refuses-and-counts": when_asked(lambda reply: {**reply, "changed": 0}),
    "refuses-and-answers": when_asked(lambda reply: {**reply, "error": {"code": "check_failed", "message": "cost"}}),
    "error-in-words": when_asked(lambda reply: {"error": "check_failed"}),
    "error-for-everything": when_asked(lambda reply: {"error": {"code": "syntax", "message": "No."}}),
}


def floats(change):
    """Changes every float in an answer and in a dump, vectors included."""
    def swap(value):
        if isinstance(value, dict):
            return {k: swap(v) for k, v in value.items()}
        if isinstance(value, list):
            return [swap(v) for v in value]
        return change(value) if isinstance(value, float) else value

    def lie(line, reply):
        return {k: swap(v) if k in ("rows", "tables") else v for k, v in reply.items()}
    return lie


# These are only wrong where a float has to be exact.
NEARLY = {
    "a-hair-out": floats(lambda v: v * (1 + 2**-50)),
    "a-billionth-out": floats(lambda v: v + 1e-9),
    "a-billionth-less": floats(lambda v: v * (1 - 1e-9)),
}


def main():
    lie, server = (TRUE | LIES | NEARLY)[sys.argv[1]], Server()
    for raw in sys.stdin.buffer:
        line = json.loads(raw)
        if sys.argv[1] == "nothing-is-saved" and "ask" in line:
            before = server.db.state
            reply = server.answer(raw)
            server.db.state = before
        else:
            reply = server.answer(raw)
            reply = lie(line, reply) if lie else reply
        if reply is not None:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
