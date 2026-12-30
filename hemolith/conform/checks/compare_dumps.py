"""Opens every data set in Hemolith and in the Python reference, and compares what each dumps.

Run it from the top folder, with the program's path: python3 hemolith/conform/checks/compare_dumps.py ./conform
"""
import json
import subprocess
import sys
from pathlib import Path

sys.path[0] = str(Path(__file__).resolve().parents[3])
from conformance.reader import Reader  # noqa: E402

# Values at the edges of each type, which the data sets don't have. A reference needs a row to point at.
EDGES = {
    "schema": """create table Post (title text optional);
        create table Edge (
          i int optional, d decimal(2) optional, whole decimal(0) optional, f float optional, t text optional,
          b boolean optional, raw bytes optional, j json optional, day date optional, clock time optional,
          moment timestamp optional, size enum('s', 'it''s', 'É') optional, one references Post optional,
          two references Post | Edge optional)""",
    "rows": {
        "Post": [{"id": "019b0000-0000-7000-8000-000000000001", "title": "é\u0000\"\\\n\u2028😀"}, {"id": "019B0000-0000-7000-8000-00000000000A"}],
        "Edge": [{"id": f"019b0000-0000-7000-8000-{n + 100:012x}", **row} for n, row in enumerate([
            {},
            {"i": 9007199254740991, "d": "0.10", "f": 0.1, "t": "", "b": False, "raw": "", "j": {"a": [1, 1.5, None, "\u00e9"]}},
            {"i": "9007199254740992", "d": "-0.01", "whole": 5, "f": -0.0, "b": True, "raw": "00FF", "j": []},
            {"i": "-9223372036854775808", "d": "792281625142643375935439503.35", "f": 1e300, "j": 0, "day": "0001-01-01"},
            {"i": "9223372036854775807", "d": 7, "f": 5e-324, "j": "text", "day": "9999-12-31", "clock": "00:00:00"},
            {"i": -9007199254740992, "f": 123456789012345680000.0, "j": 1e300, "clock": "23:59:59.999999", "size": "it's"},
            {"i": "-0", "d": "-0.00", "f": 7, "j": False, "clock": "09:30:00.500", "moment": "0001-01-01T00:00:00Z", "size": "É"},
            {"moment": "2026-12-31T09:30:00.120+10:30", "one": "019b0000-0000-7000-8000-000000000001"},
            {"moment": "9999-12-31T23:59:59.999999Z", "two": {"table": "Edge", "id": "019b0000-0000-7000-8000-000000000067"}},
            {"two": {"table": "Post", "id": "019B0000-0000-7000-8000-00000000000a"}},
        ])],
    },
}


def talk(command, lines):
    """The reply to each line, as text. Both programs get all of them at once."""
    sent = "".join(json.dumps(line) + "\n" for line in lines)
    ran = subprocess.run(command, input=sent, capture_output=True, text=True, timeout=120)
    if ran.returncode or ran.stderr:
        sys.exit(f"{command[0]} stopped with exit code {ran.returncode}. {ran.stderr[-2000:]}")
    # Not splitlines, which also splits at characters that are fine inside JSON text.
    replies = ran.stdout.removesuffix("\n").split("\n")
    if len(replies) != len(lines):
        sys.exit(f"{command[0]} gave {len(replies)} replies to {len(lines)} lines.")
    return replies


def exact(text):
    """JSON with every number kept as it's written, apart from floats. Python prints those its own way."""
    return json.loads(text, parse_int=lambda digits: ("int", digits), parse_float=lambda digits: ("float", repr(float(digits))))


def main():
    names = sorted(p.stem for p in (Path(sys.path[0]) / "conformance/data").glob("*.rows"))
    reader = Reader("conformance")
    sets = {name: {"schema": reader.data(name).schema_text, "rows": reader.data(name).rows} for name in names}
    sets["edges"] = EDGES
    lines = [line for found in sets.values() for line in ({"open": found}, {"dump": True})]
    ours = talk(sys.argv[1:], lines)
    theirs = talk([sys.executable, "conformance/reference/serve.py"], lines)
    wrong = 0
    for i, name in enumerate(sets):
        opened, dumped = exact(ours[2 * i]), exact(ours[2 * i + 1])
        if opened != {"ok": True} or theirs[2 * i] != ours[2 * i].replace(":", ": ") or dumped != exact(theirs[2 * i + 1]):
            wrong += 1
            print(f"{name}: ours {ours[2 * i][:300]} theirs {theirs[2 * i][:300]}\n  ours   {ours[2 * i + 1][:1500]}\n  theirs {theirs[2 * i + 1][:1500]}")
    print(f"{len(sets) - wrong} of {len(sets)} dumps are the same.")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
