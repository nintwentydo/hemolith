"""The runner has to fail when a program is wrong. Each lie in liar.py is one way to be wrong."""
import contextlib
import io
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conformance import run
from conformance.compare import Loose, difference, key, problem
from conformance.reader import Codes, Reader, Step
from conformance.run import Wrong, check_reply
from conformance.targets import Program, Trouble
from conformance.tests.liar import LIES, TRUE

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "sample"


def runner(*args, folder=SAMPLE):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = run.main(["--folder", str(folder), *args])
    return code, out.getvalue()


def liar(name, *args, folder=SAMPLE):
    # Only the lie that never replies needs a short wait. A busy computer can take two seconds to start Python.
    wait = "2" if name in ("hang", "skip-a-line") else "60"      # Neither ever replies.
    done = subprocess.run([sys.executable, str(HERE.parent / "run.py"), "--folder", str(folder), "--timeout", wait,
                           "--target", f"{sys.executable} {HERE / 'liar.py'} {name}", *args],
                          capture_output=True, text=True)
    return done.returncode, done.stdout + done.stderr


class Honest(unittest.TestCase):
    def test_reference_passes(self):
        code, out = runner()
        self.assertEqual(code, 0, out)
        self.assertIn("14 passed", out)

    def test_windows_line_ends_change_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            for path in filter(Path.is_file, SAMPLE.rglob("*")):
                copy = Path(folder) / path.relative_to(SAMPLE)
                copy.parent.mkdir(exist_ok=True)
                copy.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
            self.assertEqual(runner(folder=folder), runner())
            theirs, ours = ([step.sql for q in Reader(f).read_all()[0] for step in q.steps] for f in (folder, SAMPLE))
            self.assertTrue(any(ours))
            self.assertEqual(theirs, ours)
            for lie, question in [("backwards", "Parcels in number order"), ("wrong-blockers", "Scans block a delete")]:
                code, out = liar(lie, "--only", question, folder=folder)
                self.assertEqual(code, 1, out)
                self.assertNotIn("\r", out)

    def test_order_of_stored_rows_does_not_matter(self):
        for seed in "123":
            code, out = runner("--shuffle", seed)
            self.assertEqual(code, 0, out)

    def test_honest_wrappers_pass(self):
        for name in TRUE:
            code, out = liar(name)
            self.assertEqual(code, 0, out)

    def test_a_new_row_can_say_0_for_a_float(self):
        question = """=== A dial at zero
why: A float column can say 0 or 0.0. In JSON they differ, so there it has to be 0.0.
--- schema
create table Dial (n int, rate float, note json optional)
--- rows
table Dial n rate note
--- ask
insert into Dial set n = 1, rate = 0
--- changed 1
--- after
+ Dial {"n": 1, "rate": 0.0}
--- ask
insert into Dial set n = 2, rate = 5
--- changed 1
--- after
+ Dial {"n": 2, "rate": 5.0}
--- ask
insert into Dial set n = 3, rate = 0.5, note = '0.0'
--- changed 1
--- after
+ Dial {"n": 3, "rate": 0.5, "note": 0.0}
"""
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "questions").mkdir()
            Path(folder, "questions", "dial.txt").write_text(question)
            self.assertEqual(liar("nothing", folder=folder)[0], 0)
            code, out = liar("no-points", folder=folder)
        self.assertEqual(code, 1, out)
        self.assertIn("ask 3 of 3", out)


class Lies(unittest.TestCase):
    # Which question has to notice, and a word the report has to show.
    NOTICED = {
        "backwards": ("Parcels in number order", "row"),
        "drop-a-repeat": ("Parcels in number order", "row"),
        "drop-the-last-row": ("Scanned parcels count once", "row"),
        "add-a-row": ("A limit through a tie", "row"),
        "null-for-zero": ("True and one are different", "null"),
        "zero-for-null": ("Weights keep their places", "null"),
        "one-for-true": ("True and one are different", "true"),
        "text-for-numbers": ("Scanned parcels count once", '"1200"'),
        "fractions-for-ints": ("Scanned parcels count once", "1200.0"),
        "lose-decimal-places": ("Weights keep their places", '"2"'),
        "bare-value-for-a-list": ("Two steps from A", "[1, 3]"),
        "rename-a-column": ("Two steps from A", "PARCELS"),
        "wrong-type": ("Scanned parcels count once", "int"),
        "wrong-code": ("A negative cost is refused", "check_failed"),
        "unknown-code": ("A negative cost is refused", "check_failed"),
        "message-in-pieces": ("A negative cost is refused", "with a code"),
        "vague-message": ("A negative cost is refused", "cost"),
        "wrong-blockers": ("Scans block a delete", "Scan.parcel"),
        "wrong-count": ("One change and a total", "changed"),
        "another-row-changes": ("Scanned parcels count once", "@p3"),
        "a-row-goes": ("A failure undoes the first step", "@n12"),
        "a-table-goes": ("Scanned parcels count once", "Scan"),
        "a-new-id-is-random": ("Add one, then take away another", "UUIDv7"),
        "a-field-goes": ("Scanned parcels count once", "weight"),
        "fractions-in-a-dump": ("Scanned parcels count once", "it has 1.0"),
        "a-table-appears": ("Scanned parcels count once", "Extra"),
        "nothing-is-saved": ("One change and a total", "800"),
        "crash": ("Scanned parcels count once", "stopped"),
        "hang": ("Scanned parcels count once", "2 seconds"),
        "skip-a-line": ("Scanned parcels count once", "2 seconds"),
        "say-it-twice": ("Scanned parcels count once", ""),
        "nested-too-deep": ("Scanned parcels count once", "levels deep"),
        "not-json": ("Scanned parcels count once", "JSON"),
        "not-built": ("Scanned parcels count once", "not built"),
        "says-more": ("Scanned parcels count once", "partial"),
        "rows-after-a-change": ("Add one, then take away another", "columns or rows"),
        "warns": ("Scanned parcels count once", "warnings"),
        "null-error": ("Scanned parcels count once", "with a code"),
        "ok-is-one": ("Scanned parcels count once", "didn't load"),
        "opens-and-says-more": ("Scanned parcels count once", "partial"),
        "dumps-and-says-more": ("Scanned parcels count once", "partial"),
        "half-a-character": ("Scanned parcels count once", "half of a character pair"),
        "half-a-character-in-a-row": ("Scanned parcels count once", "half of a character pair"),
        "refuses-and-counts": ("A negative cost is refused", "nothing beside it"),
        "refuses-and-answers": ("Scanned parcels count once", "nothing beside it"),
        "error-in-words": ("A negative cost is refused", "with a code"),
        "error-for-everything": ("Scanned parcels count once", "syntax: No."),
    }

    def test_every_lie_is_covered(self):
        self.assertEqual(set(self.NOTICED) | {"one-line-too-many"}, set(LIES))

    def test_a_line_after_the_last_reply_is_noticed(self):
        code, out = liar("one-line-too-many", "--only", "Scanned parcels count once")
        self.assertEqual(code, 1, out)
        for words in ("After the last question", "nobody asked for", "1 passed, 1 failed"):
            self.assertIn(words, out)

    def test_each_lie_is_noticed(self):
        with ThreadPoolExecutor(8) as pool:
            replies = {name: pool.submit(liar, name, "--only", question) for name, (question, _) in self.NOTICED.items()}
        for name, (question, word) in self.NOTICED.items():
            with self.subTest(lie=name):
                code, out = replies[name].result()
                self.assertEqual(code, 1, out)
                if name == "not-built":
                    self.assertIn("1 not built", out)
                    continue
                self.assertIn("1 failed", out)
                self.assertIn(question, out)
                self.assertIn(word, out)

    def test_a_crash_shows_what_the_program_said_and_the_rest_still_run(self):
        code, out = liar("crash", "--file", "changes")
        self.assertEqual(code, 1)
        self.assertIn("the crash says why", out)
        self.assertIn("5 failed", out)

    def test_not_built_can_be_allowed(self):
        code, out = liar("not-built", "--allow-not-built")
        self.assertEqual(code, 0, out)
        self.assertIn("14 not built", out)


class Replies(unittest.TestCase):
    def reply(self, line="", raw=None):
        """What the runner makes of one line. `raw` is Python for the bytes of a line that isn't UTF-8."""
        say = f"import sys; input(); sys.stdout.buffer.write({raw or repr(line.encode())} + b'\\n'); sys.stdout.flush(); input()"
        target = Program(shlex.join([sys.executable, "-c", say]), 60)
        try:
            return target.send({"dump": True})
        finally:
            target.stop()

    def test_a_name_twice_is_refused_even_with_the_same_value(self):
        self.assertEqual(self.reply('{"rows": [[{"a": 1}]]}'), {"rows": [[{"a": 1}]]})
        for line in ('{"a": [], "a": [[1]]}', '{"rows": [[{"a": 1, "a": 2}]]}', '{"rows": [[{"a": 1, "a": 1}]]}'):
            with self.assertRaisesRegex(Trouble, "'a' is there twice"):
                self.reply(line)

    def test_a_number_is_never_rounded(self):
        for said in ("0.1", "-0.0", "0.10", "1e-3", "1E+3", "5e-324", "1.7976931348623157e308", "9007199254740993",
                     "0.30000000000000004", "100000000000000000000", "0", "-5", "0e99999999999999999999", "-0E-99999999999999999999"):
            self.assertEqual(json.dumps(self.reply(f'{{"rows": [[{said}]]}}')), json.dumps({"rows": [[json.loads(said)]]}))
        for said in ("0.10000000000000001", "1.0000000000000001e+0", "5.9604644775390625e-8", "-1e-500", "1e-500", "1e999", "1e99999999999999999999", "1e-99999999999999999999", "-0",
                     "9007199254740993.0", "0.30000000000000004000000000000001"):
            with self.assertRaisesRegex(Trouble, f"{re.escape(said)} isn't"):
                self.reply(f'{{"rows": [[{said}]]}}')

    def test_a_float_field_can_say_a_whole_number_only_if_it_is_the_float(self):
        for said in (5, 5.0, 10**16, 10**23, -(2**53)):
            self.assertEqual(key("float", said), key("float", float(said)))
        for said, near in [(2**53 + 1, 2.0**53), (10**16 + 1, 1e16), (int(1e23), 1e23), (10**400, 1e300), (True, 1.0)]:
            self.assertNotEqual(key("float", said), key("float", near))

    def test_a_reply_nests_as_deep_as_json_can_and_no_deeper(self):
        for depth, fine in [(150, True), (600, False), (7000, False)]:
            line = '{"rows": ' + "[" * depth + "]" * depth + "}"
            if fine:
                self.assertEqual(list(self.reply(line)), ["rows"])
            else:
                with self.assertRaisesRegex(Trouble, "levels deep"):
                    self.reply(line)

    def test_the_deepest_reply_holds_500_lists_and_objects(self):
        """What's inside the deepest one doesn't count, so 0 there is as fine as nothing."""
        for inside in ("", "0", '"x"'):
            self.assertEqual(list(self.reply('{"rows": ' + "[" * 499 + inside + "]" * 499 + "}")), ["rows"])
            with self.assertRaisesRegex(Trouble, "levels deep"):
                self.reply('{"rows": ' + "[" * 500 + inside + "]" * 500 + "}")

    def quick(self, code, wait=2):
        return Program(shlex.join([sys.executable, "-c", f"import os, subprocess, sys, time\n{code}"]), wait)

    def test_a_program_that_never_reads_does_not_hang_the_runner(self):
        """A megabyte doesn't fit in the pipe, so writing it waits for the program."""
        start, target = time.monotonic(), self.quick("os.close(1); time.sleep(100)")
        with self.assertRaises(Trouble):
            target.ask("select '" + "a" * 2**20 + "' as x from T", {})
        self.assertLess(time.monotonic() - start, 60)       # Well before the program would end by itself.

    def test_a_program_that_leaves_something_running_does_not_hang_the_runner(self):
        """The one left behind still holds the output open."""
        for more in ("", ", start_new_session=True"):
            start, target = time.monotonic(), self.quick(f"input(); subprocess.Popen(['sleep', '100']{more}); sys.exit(4)")
            with self.assertRaisesRegex(Trouble, "didn't reply|exit code 4"):
                target.send({"dump": True})
            self.assertLess(time.monotonic() - start, 60)       # Well before the program would end by itself.

    def test_how_a_program_ends_counts(self):
        honest = "for line in sys.stdin: print('{}', flush=True)\n"
        for after, wrong in [("", None), ("time.sleep(0.2)", None), ("print('{}', flush=True)", "nobody asked for"),
                             ("print('{}', flush=True); time.sleep(30)", "nobody asked for"), ("sys.exit(5)", "exit code 5"),
                             ("os.kill(os.getpid(), 9)", "exit code -9"), ("time.sleep(30)", "kept running"),
                             ("sys.stdout.write('half a line'); sys.stdout.flush()", "nobody asked for")]:
            with self.subTest(after):
                target = self.quick(honest + after, 60)
                self.assertEqual(target.send({"dump": True}), {})
                target.timeout = 2 if "sleep(30)" in after else 60
                if wrong is None:
                    target.close()
                    continue
                with self.assertRaisesRegex(Trouble, wrong):
                    target.close()

    ECHO = "for line in sys.stdin: print('{}', flush=True)\n"

    def test_what_a_program_writes_after_its_last_reply_counts_even_with_no_line_end(self):
        """What's left behind still holds the output open, so the runner never sees the end of it."""
        for left in ("", "subprocess.Popen(['sleep', '100'])", "subprocess.Popen(['sleep', '100'], start_new_session=True)"):
            for said, wrong in [("", False), ("junk", True), ("{}", True), (" ", True), ("{}\n", True), ("junk\n{", True)]:
                with self.subTest(left=left, said=said):
                    target = self.quick(f"{self.ECHO}os.write(1, {said.encode()!r}); {left}", 60)
                    self.assertEqual(target.send({"dump": True}), {})
                    if wrong:
                        with self.assertRaisesRegex(Trouble, "nobody asked for"):
                            target.close()
                    else:
                        target.close()

    def test_what_a_program_writes_between_two_requests_counts_even_with_no_line_end(self):
        for said in ("junk", "junk\n", '{"a": '):
            with self.subTest(said):
                target = self.quick(f"for line in sys.stdin: os.write(1, b'{{}}\\n' + {said.encode()!r})", 60)
                self.assertEqual(target.send({"dump": True}), {})
                with self.assertRaisesRegex(Trouble, "nobody asked for"):
                    target.send({"dump": True})

    def test_a_reply_needs_its_line_end(self):
        target = self.quick("input(); os.write(1, b'{}')", 60)
        with self.assertRaisesRegex(Trouble, "stopped, with exit code 0"):
            target.send({"dump": True})

    def test_a_long_reply_arrives_whole(self):
        target = self.quick("for line in sys.stdin: print(line.strip(), flush=True)", 60)
        for size in (0, 2**16 - 9, 2**16, 2**20):
            self.assertEqual(target.send({"a": "x" * size}), {"a": "x" * size})
        target.close()

    def test_a_program_can_say_a_lot_on_standard_error(self):
        """Only the end of it is ever read, so it can't fill the runner's memory."""
        for after, wrong in [("", None), ("sys.exit(3)", "exit code 3 .*(?s:.*)the last words$")]:
            with self.subTest(after):
                target = self.quick(f"{self.ECHO}for _ in range(32): os.write(2, b'x' * 2**20)\nos.write(2, b'the last words'); {after}", 60)
                self.assertEqual(target.send({"dump": True}), {})
                tracemalloc.start()
                self.addCleanup(tracemalloc.stop)
                if wrong:
                    with self.assertRaisesRegex(Trouble, wrong):
                        target.close()
                else:
                    target.close()
                self.assertLess(tracemalloc.get_traced_memory()[1], 2**20)
                tracemalloc.stop()

    def test_a_program_that_closes_its_output_does_not_hang_the_runner(self):
        target = Program(shlex.join([sys.executable, "-c", "import os, time; input(); os.close(1); time.sleep(60)"]), 3)
        with self.assertRaisesRegex(Trouble, "closed its output"):
            target.send({"dump": True})

    def test_a_reply_that_cannot_be_read_is_a_failure(self):
        for line in ("sorry", '{"rows": [[NaN]]}', "[" * 100_000, "9" * 5000, '{"rows": [["\\ud800"]]}'):
            with self.assertRaisesRegex(Trouble, "Can't read the reply"):
                self.reply(line)
        for code in ("b'{\"rows\": \"\\xff\"}'", "'{\"rows\": 1}'.encode('utf-16-be')", "b'{\"rows\": \"\\xed\\xa0\\x80\"}'"):
            with self.assertRaisesRegex(Trouble, "Can't read the reply"):
                self.reply(raw=code)

    def test_an_error_is_an_object_with_a_code(self):
        self.assertEqual(self.reply('{"error": {"code": "syntax"}}'), {"error": {"code": "syntax"}})
        self.assertEqual(self.reply('{"error": {"code": "syntax", "message": "No."}}')["error"]["message"], "No.")
        for error in ('{"code": "syntax", "message": {"cost": 1}}', '{"code": "syntax", "message": null}', '"syntax"', "[]", "{}", "false", "null", '{"code": 5}', '{"code": null}'):
            with self.assertRaisesRegex(Trouble, "with a code"):
                self.reply(f'{{"error": {error}}}')


def nearly(rate="0", spot="null"):
    """A question about scores, beside a float and a vector that both have to be exact."""
    return f"""=== A score in a list, beside a place
why: Both notes have the one word, and nothing else, so each scores ln(1 + 0.5 / 2.5) = 0.1823215567939546.
reading: search-ties
--- schema
create table Note (n int, body text, rate float, rank float optional, spot vector(2) optional); create text index on Note (body)
--- rows
table Note n body rate spot
a [1, "red", {rate}, {spot}]
b [2, "red", 0, null]
--- ask
select n, score(body, 'red') as score, list(score(body, 'red') from Note) as every, rate, spot from Note order by score desc
--- answer
{{"n": "int", "score": "float~", "every": "list(float~)", "rate": "float", "spot": "vector(2)"}}
[1, 0.1823215567939546, [0.1823215567939546, 0.1823215567939546], {rate}, {spot}]
[2, 0.1823215567939546, [0.1823215567939546, 0.1823215567939546], 0, null]
"""


SAVED = nearly().split("--- ask")[0] + """--- ask
update Note set rank = score(body, 'red') where n = 1; insert into Note set n = 3, body = 'x', rate = 0, rank = score(one(Note where n = 1).body, 'red')
--- changed 2
--- after
~ a {"rank~": 0.1823215567939546}
+ Note {"n": 3, "body": "x", "rate": 0, "rank~": 0.1823215567939546}
--- ask
select rank from Note where n = 1
--- answer
{"rank": "float~"}
[0.1823215567939546]
"""


class Closeness(unittest.TestCase):
    """`~` lets a score be a hair out. It can't hide a mistake, and nothing else gets any closer to passing."""

    def ask(self, lie, text):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "questions").mkdir()
            Path(folder, "questions", "near.txt").write_text(text)
            return liar(lie, folder=folder)

    def passes(self, lie, text):
        code, out = self.ask(lie, text)
        self.assertEqual(code, 0, out)

    def fails(self, lie, text, word):
        code, out = self.ask(lie, text)
        self.assertEqual(code, 1, out)
        self.assertIn(word, out)

    def test_only_a_marked_column_can_be_a_hair_out(self):
        for text in (nearly(), nearly("0.7", "[0.1, 2]"), SAVED):
            self.passes("nothing", text)
        self.passes("a-hair-out", nearly())
        self.fails("a-billionth-less", nearly(), "'score' should be 0.1823215567939546")
        self.fails("a-billionth-out", nearly(), "'score' should be 0.1823215567939546")
        self.fails("a-hair-out", nearly().replace('"score": "float~"', '"score": "float"'), "'score' should be 0.1823215567939546")
        self.fails("a-hair-out", nearly().replace("list(float~)", "list(float)"), "'every' should be")
        self.fails("a-hair-out", nearly(rate="0.7"), "'rate' should be 0.7")
        self.fails("a-hair-out", nearly(spot="[0.1, 2]"), "'spot' should be [0.1, 2]")

    def test_a_saved_score_can_be_a_hair_out_too(self):
        self.passes("a-hair-out", SAVED)
        self.fails("a-billionth-less", SAVED, "should have")
        self.fails("a-hair-out", SAVED.replace('~ a {"rank~"', '~ a {"rank"'), "should have rank = 0.1823215567939546")
        self.fails("a-hair-out", SAVED.replace('"rate": 0, "rank~"', '"rate": 0, "rank"'), "new row")
        self.fails("nothing", SAVED.replace('"rate": 0, "rank~": 0.1823215567939546', '"rate": 0, "rank~": 0.1823215577939546'), "new row")
        for wrong in ('{"n~": 1}', '{"rank~": null}', '{"rank~": 1, "rank": 1}', '{"id~": "x"}', '{"spot~": [1, 2]}'):
            self.fails("nothing", SAVED.replace('~ a {"rank~": 0.1823215567939546}', "~ a " + wrong), "--- after")

    def test_how_close_is_close_enough(self):
        def fits(expected, actual, type="float~", said="float"):
            return difference([("x", type)], Loose.in_order([[expected]]), {"columns": [["x", said]], "rows": [[actual]]}) is None
        for a, b, fine in [(1.0, 1 + 9e-13, True), (1.0, 1 + 2e-12, False), (1e6, 1e6 + 9e-7, True), (1e6, 1e6 + 2e-6, False), (0.0, 9e-13, True),
                           (0.0, 2e-12, False), (0.25, 0.25 + 1e-9, False), (5.0, 5, True), (None, None, True), (0.0, None, False), (None, 0.0, False),
                           (1.0, "1.0", False), (1.0, True, False), (0.0, False, False), (0.0, -0.0, False), (0.5, -0.5, False), (1e300, 10**400, False),
                           (1.0, [1.0], False)]:
            with self.subTest(a=a, b=b):
                self.assertEqual(fits(a, b), fine)
        self.assertFalse(fits(1.0, 1 + 1e-15, "float"))
        self.assertFalse(fits(1.0, 1.0, "float~", "float~"))
        self.assertFalse(fits(1.0, 1.0, "float~", "decimal"))
        self.assertTrue(fits([1.0, None], [1 + 1e-15, None], "list(float~)", "list(float)"))
        self.assertTrue(fits(Loose.any_order([1.0, 2.0]), [2 + 1e-15, 1.0], "list(float~)", "list(float)"))
        self.assertFalse(fits(Loose.any_order([1.0, 1.0]), [1.0, 2.0], "list(float~)", "list(float)"))
        self.assertFalse(fits([[1, 1.0]], [[2, 1.0]], "list(int, float~)", "list(int, float)"))
        self.assertTrue(fits([[1, 1.0]], [[1, 1 + 1e-15]], "list(int, float~)", "list(int, float)"))
        self.assertIsNotNone(problem("int~", 1))

    def test_a_vector_is_exact(self):
        self.assertEqual(key("vector(2)", [5, 0.1]), key("vector(2)", [5.0, 0.1]))
        for other in ([5, 0.10000000000000002], [0.1, 5], [5], ["5", 0.1], [5, -0.1], None, [-0.0, 0.1]):
            self.assertNotEqual(key("vector(2)", [5, 0.1]), key("vector(2)", other))
        for type, value in [("vector(2)", [1]), ("vector(2)", 1), ("vector(1)", [None]), ("vector(1)", [True]), ("vector(1)", ["1"]), ("vector(1)", [0.1234567891]),
                            ("vector(1)", [1e39]), ("vector", [1]), ("vector(0)", []), ("vector(2, dot)", [1, 2])]:
            self.assertIsNotNone(problem(type, value), (type, value))
        self.assertIsNone(problem("vector(3)", [0.12345679, -5, 1e-45]))
        self.assertIsNone(problem("list(vector(2), int)", [[[1, 2], 5]]))


class Filters(unittest.TestCase):
    def test_no_questions_is_a_failure(self):
        code, out = runner("--only", "no such question")
        self.assertEqual(code, 1)
        self.assertIn("No questions", out)

    def test_codes_are_translated(self):
        with tempfile.TemporaryDirectory() as folder:
            codes = Path(folder) / "codes.json"
            codes.write_text('{"syntax": "check_failed"}')
            code, out = liar("wrong-code", "--only", "A negative cost", "--codes", str(codes))
        self.assertEqual(code, 0, out)


    def refused(self, codes, question="A negative cost"):
        """Every refusal says syntax here, and this one should be check_failed."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "codes.json"
            path.write_text(codes if isinstance(codes, str) else json.dumps(codes))
            return liar("wrong-code", "--only", question, "--codes", str(path))

    def test_a_code_can_mean_one_of_several(self):
        code, out = self.refused({"syntax": ["bad_count", "check_failed"]})
        self.assertEqual(code, 0, out)
        self.assertIn("1 refusal passed only because --codes gives its code several meanings:\n  syntax as check_failed: 1", out)

    def test_a_list_that_does_not_fit_still_fails(self):
        for wrong in (["bad_count", "unknown_field"], ["syntax", "bad_count"], ["bad_count"]):
            code, out = self.refused({"syntax": wrong})
            self.assertEqual(code, 1, out)
            self.assertIn("1 failed", out)
            self.assertIn("should be refused with check_failed, and it was refused with syntax", out)
            self.assertEqual("0 refusals passed only because" in out, len(wrong) > 1, out)

    def test_a_list_only_counts_where_it_was_needed(self):
        """The same code for both sides passes by itself, and a list of one is only a translation."""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "codes.json"
            for codes, said in [({"check_failed": ["check_failed", "bad_value"]}, "0 refusals passed only because"), ({"check_failed": ["check_failed"]}, ""),
                                ({"check_failed": ["check_failed", "check_failed"]}, "")]:
                path.write_text(json.dumps(codes))
                code, out = liar("nothing", "--only", "A negative cost", "--codes", str(path))
                self.assertEqual(code, 0, out)
                self.assertEqual("only because" in out, bool(said), out)
                self.assertIn(said, out)

    def test_a_plain_translation_never_counts(self):
        """Even when another code in the file has a list."""
        for ours in ("check_failed", ["check_failed", "check_failed"]):
            code, out = self.refused({"syntax": ours, "bad_limit": ["bad_count", "syntax"]})
            self.assertEqual(code, 0, out)
            self.assertIn("0 refusals passed only because --codes gives their code several meanings.", out)

    def test_blockers_are_checked_under_any_name(self):
        step = Step(1, "delete Address where true", code="delete_blocked", blockers=[{"table": "Shipment", "field": "to", "count": 2}])
        for name, codes in [("delete_blocked", {}), ("in_use", {"in_use": "delete_blocked"}), ("in_use", {"in_use": ["delete_blocked", "syntax"]})]:
            for blockers, fits in [(step.blockers, True), ([{**step.blockers[0], "count": 1}], False), ([], False), (None, False)]:
                reply = {"error": {"code": name, "message": "", **({} if blockers is None else {"blockers": blockers})}}
                with self.subTest(name=name, codes=codes, blockers=blockers):
                    if fits:
                        check_reply(step, reply, None, Codes(codes))
                    else:
                        self.assertRaisesRegex(Wrong, "The blockers should be Shipment.to 2", check_reply, step, reply, None, Codes(codes))

    def test_a_file_of_codes_has_to_make_sense(self):
        for codes, why in [({"syntax": "chek_failed"}, "chek_failed"), ({"syntax": ["check_failed", "nope"]}, "nope"), ({"syntax": []}, "syntax"),
                           ({"syntax": {"check_failed": "set cost"}}, "syntax"),
                           ({"syntax": 5}, "syntax"), ({"syntax": [["check_failed"]]}, "syntax"), (["syntax"], "object"), ("{", "JSON"),
                           ('{"syntax": "check_failed", "syntax": "bad_count"}', "twice")]:
            code, out = self.refused(codes)
            self.assertEqual(code, 1, out)
            self.assertIn("Can't use the codes", out)
            self.assertIn(why, out)
            self.assertNotIn("Traceback", out)
            self.assertNotIn("passed", out)


class Exact(unittest.TestCase):
    """A file called refusals.json beside the codes says which of the program's own codes a refusal gets."""
    COST, STEP, BLOCK = "A negative cost is refused", "A failure undoes the first step", "Scans block a delete"

    def run_with(self, exact, codes, *args, lie="wrong-code"):
        """Every refusal says syntax here, unless the lie is another one."""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "codes.json").write_text(json.dumps(codes))
            (Path(folder) / "refusals.json").write_text(exact if isinstance(exact, str) else json.dumps(exact))
            return liar(lie, "--codes", str(Path(folder) / "codes.json"), *args)

    def test_only_the_exact_code_passes(self):
        """Whatever the codes file says that code usually means."""
        for codes, exact, fits in [({"syntax": "check_failed"}, "syntax", True), ({"syntax": "bad_count"}, "syntax", True), ({}, "syntax", True),
                                   ({"syntax": "check_failed", "broken": "check_failed"}, "broken", False), ({"syntax": "check_failed"}, "check_failed", False)]:
            with self.subTest(codes=codes, exact=exact):
                code, out = self.run_with({"some": {"changes.txt": {self.COST: [exact]}}}, codes, "--only", self.COST)
                self.assertEqual(code, 0 if fits else 1, out)
                self.assertIn("1 passed" if fits else f"It should be refused with {exact}, and it was refused with syntax", out)

    def test_a_refusal_in_a_whole_file_needs_one_if_several_codes_fit(self):
        """Then nothing is asked at all. A chosen question makes no difference."""
        listed = {self.COST: ["syntax"], self.STEP: ["not_one"]}
        for codes, titles, missing in [({"syntax": "check_failed"}, {}, self.COST), ({"broken": "check_failed"}, {}, self.COST), ({"syntax": "check_failed", "broken": "check_failed"}, {}, self.COST),
                                       ({"broken": "not_one"}, {self.COST: ["check_failed"]}, self.STEP), ({"broken": "check_failed", "lost": "not_one"}, listed, ""),
                                       ({"broken": "unknown_field"}, {}, ""), ({"not_one": "check_failed"}, {self.COST: ["check_failed"]}, "")]:
            with self.subTest(codes=codes, titles=list(titles)):
                _, out = self.run_with({"every": {"changes.txt": titles}}, codes, "--only", self.BLOCK, lie="nothing")
                self.assertEqual("1 passed" in out, not missing, out)
                self.assertEqual("Can't use the codes" in out, bool(missing), out)
                self.assertIn(missing, out)

    def test_one_that_does_not_match_the_questions_stops_it(self):
        for exact, why in [({"some": {"nope.txt": {self.COST: ["syntax"]}}}, "nope.txt"), ({"some": {"changes.txt": {"Nope": ["syntax"]}}}, "Nope"), ({"some": {"basics.txt": {self.COST: ["syntax"]}}}, self.COST),
                           ({"some": {"changes.txt": {self.COST: ["syntax", "syntax"]}}}, '["syntax", "syntax"]'), ({"some": {"changes.txt": {self.COST: []}}}, "each refusal"),
                           ({"every": {"nope.txt": {}}}, "nope.txt"), ({"some": {"changes.txt": {self.COST: ["sintax"]}}}, "sintax"), ({"some": {"changes.txt": {self.COST: "syntax"}}}, "a list"),
                           ({"places": {"type": {"syntax": "sintax"}}}, "sintax"), ({"places": {"type": {"sintax": "syntax"}}}, "sintax"), ({"places": {"type": "syntax"}}, "places"),
                           ({"all": {}}, "all"), ({"some": []}, "some"), ("{", "JSON"), ([], "object")]:
            with self.subTest(why):
                code, out = self.run_with(exact, {"syntax": "check_failed"}, "--only", self.BLOCK, lie="nothing")
                self.assertEqual(code, 1, out)
                self.assertIn("Can't use the codes", out)
                self.assertIn(why, out)
                self.assertNotIn("Traceback", out)
                self.assertNotIn("passed", out)


class Readme(unittest.TestCase):
    def test_its_example_passes(self):
        example = re.search(r"```text\n(.*?)```", (HERE.parent / "README.md").read_text(), re.S)[1]
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "questions").mkdir()
            Path(folder, "questions", "readme.txt").write_text(example)
            code, said = runner(folder=folder)
        self.assertEqual(code, 0, said)
        self.assertIn("1 passed", said)


if __name__ == "__main__":
    unittest.main()
