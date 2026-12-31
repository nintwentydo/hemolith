"""Answers the JSON lines described in format.md, one line in and one line out.

Run it with python3 conformance/reference/serve.py.
"""
import json
import resource
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path[0] = str(Path(__file__).resolve().parents[2])

from conformance.reference.database import Database, reply  # noqa: E402
from conformance.reference.errors import Refused, place  # noqa: E402
from conformance.reference.evaluate import MOST_WORK  # noqa: E402
from conformance.reference.values import parse_json  # noqa: E402

# A request can nest 128 levels, and each level takes several calls. This leaves plenty of room.
sys.setrecursionlimit(20_000)


class Server:
    def __init__(self, most_work=MOST_WORK):
        self.db = Database(most_work)

    def answer(self, raw):
        """Takes one line as bytes and gives the reply as an object."""
        text = ""
        try:
            line = self.read(raw)
            text = line.get("ask", "")
            if "open" in line:
                self.db.open(line["open"].get("schema", ""), line["open"].get("rows", {}))
                return {"ok": True}
            if "ask" in line:
                return reply(*self.db.ask(text, line.get("params")))
            if "dump" in line:
                return {"tables": self.db.dump()}
            raise Refused("syntax", "A line needs open, ask or dump.")
        except Refused as error:
            return self.refusal(error, text)
        except RecursionError:
            return self.refusal(Refused("too_deep", "This is nested too deeply."), text)
        except MemoryError:
            return self.refusal(Refused("work_limit", "This request needs too much memory."), text)

    def read(self, raw):
        try:
            line = parse_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise Refused("syntax", f"This line isn't JSON in UTF-8: {error}") from None
        fits = isinstance(line, dict) and isinstance(line.get("ask", ""), str) and isinstance(
            line.get("params"), dict | None)
        start = line.get("open", {}) if isinstance(line, dict) else None
        if not fits or not isinstance(start, dict) or not isinstance(start.get("schema", ""), str):
            raise Refused("syntax", "This line doesn't have the shape format.md describes.")
        rows = start.get("rows", {})
        if not isinstance(rows, dict) or not all(isinstance(r, list) and all(isinstance(x, dict) for x in r)
                                                 for r in rows.values()):
            raise Refused("syntax", "rows needs an object with a list of rows for each table.")
        return line

    def refusal(self, error, text):
        found = {"code": error.code, "message": error.message}
        if error.at is not None:
            found["line"], found["column"] = place(text, error.at)
        if error.blockers:
            found["blockers"] = error.blockers
        if error.misfits:
            found["misfits"] = error.misfits
        return {"error": found}


def cap_memory(most=2**30):
    """Holds this process to a gigabyte, so a huge request is refused and doesn't take the whole machine's memory."""
    resource.setrlimit(resource.RLIMIT_AS, (most, resource.getrlimit(resource.RLIMIT_AS)[1]))


def main():
    cap_memory()
    server = Server(int(sys.argv[1]) if len(sys.argv) > 1 else MOST_WORK)
    for raw in sys.stdin.buffer:
        print(json.dumps(server.answer(raw)), flush=True)


if __name__ == "__main__":
    main()
