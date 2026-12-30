"""Changes one thing at random in an honest reply. Apart from a few harmless changes, it has to be noticed."""
import copy
import json
import random
import unittest
from pathlib import Path

from conformance import generate, run
from conformance.reader import Reader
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
            if target.changed:
                self.assertEqual(outcome, "noticed", (case.text, *target.changed))
                noticed += 1
        self.assertGreater(noticed, 600)


if __name__ == "__main__":
    unittest.main()
