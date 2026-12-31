"""Changes one thing at random in an honest reply. Apart from a few harmless changes, it has to be noticed."""
import copy
import json
import random
import unittest
from pathlib import Path

from conformance import generate, run
from conformance.compare import close, split_type
from conformance.reader import Reader
from conformance.reference import text as t
from conformance.reference.serve import Server
from conformance.targets import Program

SAMPLE = Path(__file__).resolve().parent / "sample"


def deep(levels):
    value = 1
    for _ in range(levels):
        value = [value]
    return value


JUNK = [None, True, False, 0, 1, -1, 1.0, -0.0, 10**16 + 1, 10**400, "", "x", "1", "\ud800", [], {}, [None], {"code": "syntax"},
        deep(200), deep(3000)]


def places(value, at=()):
    """Every place in a reply, as the steps that lead there."""
    yield at
    if isinstance(value, (dict, list)):
        for step, inner in value.items() if isinstance(value, dict) else enumerate(value):
            yield from places(inner, (*at, step))


def meddle(reply, rng):
    reply = copy.deepcopy(reply)
    at = rng.choice(list(places(reply)))
    if not at:
        return rng.choice([rng.choice(JUNK), {**reply, "x": 1}, {**reply, "error": None}, {**reply, "ok": True}, {**reply, "changed": 0}])
    box = reply
    for step in at[:-1]:
        box = box[step]
    old, way = box[at[-1]], rng.choice(["junk", "near", "near", "gone", "again"])
    if way == "gone":
        del box[at[-1]]
    elif way == "again" and isinstance(box, list):
        box.append(old)
    elif way == "near" and old is not None:
        near = {bool: lambda v: [int(v), not v], int: lambda v: [v + 1, float(v), str(v), -v - 1], list: lambda v: [v[1:], [*v, None]],
                float: lambda v: [v * (1 + 2**-52) + 5e-324, str(v)], str: lambda v: [v + " ", v[:-1], v + "0", v + "\n", v.swapcase() + "x"],
                dict: lambda v: [{**v, "extra": None}]}
        box[at[-1]] = rng.choice(near[type(old)](old))
    else:
        box[at[-1]] = rng.choice(JUNK)
    return reply


def harmless(reply):
    """A reply without what nobody promises: the order of rows, and what an error says besides its code."""
    if not isinstance(reply, dict):
        return reply
    if isinstance(reply.get("error"), dict) and len(reply) == 1 and isinstance(reply["error"].get("message", ""), str):
        return {"error": reply["error"].get("code")}

    def in_any_order(rows):
        return sorted(map(json.dumps, rows)) if isinstance(rows, list) else rows
    tables = reply.get("tables")
    return {**reply, "rows": in_any_order(reply.get("rows")), "no rows": "rows" not in reply,
            "tables": {name: in_any_order(rows) for name, rows in tables.items()} if isinstance(tables, dict) else tables}


def a_hair_out(types, reply, said):
    """Whether the only change is to a score, and so small that any program could have given it."""
    def fits(type, old, new):
        name, items = split_type(type)
        if name == "float~":
            return close(old, new)
        if name == "list" and isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
            return all(row_fits(items, *(([a], [b]) if len(items) == 1 else (a, b))) for a, b in zip(old, new))
        return json.dumps(old) == json.dumps(new)

    def row_fits(types, old, new):
        return isinstance(new, list) and len(new) == len(types) and all(map(fits, types, old, new))
    if not isinstance(said, dict) or json.dumps({**said, "rows": 0}) != json.dumps({**reply, "rows": 0}):
        return False
    old, new = reply["rows"], said.get("rows")
    return isinstance(new, list) and len(old) == len(new) and all(row_fits(types, a, b) for a, b in zip(old, new))


def written_another_way(floats, reply, said):
    """Whether the only change is 5 for 5.0, or 5.0 for 5, in a saved float or vector. format.md says they're the same."""
    def as_float(value):
        if isinstance(value, list):
            return list(map(as_float, value))
        return float(value) if type(value) is int and abs(value) < 2**53 else value

    def plain(value, *at):
        """Floats start at ("tables", the table, the field). Everything else stays as it is."""
        if isinstance(value, dict):
            return {name: plain(inner, *at, name) for name, inner in value.items()}
        if len(at) == 2 and isinstance(value, list):
            return [plain(row, *at) for row in value]
        return as_float(value) if len(at) == 3 and at[0] == "tables" and at[1:] in floats else value
    return json.dumps(plain(reply)) == json.dumps(plain(said))


class Meddler(Program):
    """The reference, with one of its replies changed."""
    def __init__(self, seed):
        super().__init__("nothing", 1)
        self.server, self.rng = Server(), random.Random(seed)

    def start_again(self, last):
        self.count, self.at, self.changed = 0, self.rng.randint(1, last), None

    def exchange(self, message):
        reply = said = self.server.answer(json.dumps(message).encode())
        self.count += 1
        if self.count == self.at:
            said = meddle(reply, self.rng)
            if json.dumps(harmless(said)) != json.dumps(harmless(reply)):
                self.changed = json.dumps(reply)[:300], json.dumps(said)[:300]
                self.pair = reply, said
        return json.dumps(said).encode()


class Meddling(unittest.TestCase):
    def test_the_runner_notices(self):
        questions, _ = Reader(SAMPLE).read_all()
        target, noticed = Meddler(1), 0
        for _ in range(1500):
            q = target.rng.choice(questions)
            target.start_again(1 + 2 * len(q.steps))
            (_, outcome, text), = run.ask_all([q], target)
            text.encode()       # It has to be possible to print it.
            if target.changed:
                self.assertEqual(outcome, "failed", (q.title, *target.changed))
                noticed += 1
        self.assertGreater(noticed, 1000)

    def test_the_generator_notices(self):
        maker, checks, noticed = generate.Maker(1), generate.Checks(None), 0
        checks.program = target = Meddler(1)
        for n in range(1000):
            if n % 8 == 0:
                tables, rows = maker.data()
            case = generate.Case(tables, rows, maker.request(), maker.params)
            asked = checks.ask(case)
            target.start_again(3)
            try:
                outcome = checks.compare_program(case, asked)
            except generate.Different as error:
                outcome = "noticed"
                str(error).encode()
            if target.changed and written_another_way(case.floats, *target.pair):
                self.assertNotEqual(outcome, "noticed", (case.text, *target.changed))
            elif target.changed and asked.answer and a_hair_out(list(map(str, asked.answer.types)), *target.pair):
                self.assertNotEqual(outcome, "noticed", (case.text, *target.changed))
            elif target.changed:
                self.assertEqual(outcome, "noticed", (case.text, *target.changed))
                noticed += 1
        self.assertGreater(noticed, 600)

    def test_only_a_score_can_be_a_hair_out(self):
        """The random changes above might never nudge a score, so this one always does."""
        tables = tuple(t.parse("create table Note (n int, rate float, body text); create text index on Note (body)"))
        rows = {"Note": [{"id": generate.row_id(1), "n": 1, "rate": 0.7, "body": "red"}, {"id": generate.row_id(2), "n": 2, "rate": 0.3, "body": "blue"}]}

        class Nudger(Program):
            def __init__(self, by):
                super().__init__("nothing", 1)
                self.server, self.by = Server(), by

            def exchange(self, message):
                reply = self.server.answer(json.dumps(message).encode())
                for row in reply.get("rows", []):
                    row[:] = [v * (1 + self.by) if isinstance(v, float) else v for v in row]
                return json.dumps(reply).encode()
        for column, by, fine in [("score(body, 'red')", 0, True), ("score(body, 'red')", 2**-52, True), ("score(body, 'red')", 1e-9, False),
                                 ("rate", 0, True), ("rate", 2**-52, False)]:
            with self.subTest(column, by=by):
                checks = generate.Checks(None)
                checks.program = Nudger(by)
                case = generate.Case(tables, rows, tuple(t.parse(f"select n, {column} as a from Note where n = 1")), {})
                if fine:
                    self.assertEqual(checks.compare_program(case, checks.ask(case)), "agreed")
                else:
                    with self.assertRaises(generate.Different):
                        checks.compare_program(case, checks.ask(case))


if __name__ == "__main__":
    unittest.main()
