"""Makes sure that every error code a request can get is one the questions know, or is translated in codes.json.

Run it from the top folder: python3 hemolith/conform/checks/codes.py
"""
import json
import re
import sys
from pathlib import Path

TOP = Path(__file__).resolve().parents[3]
sys.path[0] = str(TOP)
from conformance.reader import known_codes  # noqa: E402

# No question means any of these, so a question that gets one has to fail.
ON_PURPOSE = {
    # Limits of what can be stored, which the reference doesn't have.
    "numbers_ran_out", "slots_ran_out", "key_too_long", "reply_too_long",
    # Writes with an ID. No question sends one.
    "write_id_reused", "write_expired", "bad_write_id",
    # Nothing stops a question.
    "stopped",
    # A limit on work that only Hemolith has. A client gets `work_limit` for it.
    "too_much_work",
    # Logins. The questions run as someone who can do everything.
    "missing_permission",
    # Something's broken, or the caller did the steps in the wrong order.
    "impossible", "damaged", "schema_changed",
}


def main():
    known, translated, found = known_codes(), json.loads((TOP / "hemolith/conform/codes.json").read_text()), set()
    # A code from hemolith/value never gets out: hemolith/run gives its own kind for it.
    for name in ("query/errors", "schema/error", "run/error"):
        codes = set(re.findall(r'^ +\.\w+(?:\(_\))? => "([a-z0-9_]+)",$', (TOP / f"hemolith/{name}.blood").read_text(), re.M))
        if len(codes) < 40:
            sys.exit(f"Only {len(codes)} codes in {name}.blood, so this has stopped reading it properly.")
        found |= codes
    problems = [f"{c} isn't translated" for c in sorted(found - known - translated.keys() - ON_PURPOSE)]
    problems += [f"{c} is translated, but nothing gives it" for c in sorted(translated.keys() - found)]
    problems += [f"{c} is translated, but the questions use it" for c in sorted(translated.keys() & known)]
    # A code can stand for a few of theirs, if both words are fair.
    for c, to in sorted(translated.items()):
        problems += [f"{c} becomes {t}, which isn't in format.md" for t in ([to] if isinstance(to, str) else to) if t not in known]
    # refusals.json has the exact code for a refusal, and what a code means in some places.
    listed = json.loads((TOP / "hemolith/conform/refusals.json").read_text())
    exact = {c for part in ("every", "some") for titles in listed[part].values() for codes in titles.values() for c in codes}
    problems += [f"{c} is in refusals.json, but nothing gives it" for c in sorted((exact | {c for codes in listed.get("places", {}).values() for c in codes}) - found)]
    problems += [f"{c} is left out on purpose, but nothing gives it" for c in sorted(ON_PURPOSE - found)]
    print("\n".join(problems) or f"All {len(found)} codes are known, translated or left out on purpose.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
