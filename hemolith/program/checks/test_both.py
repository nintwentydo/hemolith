#!/usr/bin/env python3
"""Tests of what both.py forgives after a disk lied: a folder that the server says it can't delete, and nothing else.

    python3 hemolith/program/checks/test_both.py
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

from both import Bad, left_behind

LOGS = "what's still in it may not be the server's: {}. The rest is gone"
UNSURE = "the server can't be sure that the file called {} in it is from this database"
BLANK, NOT_BLANK = bytes(4096) + b"a root", b"Hemolith" + bytes(4096)
# A log can begin with blank blocks, and its first one with something in it can lack its first sector.
TORN, NOT_TORN = bytes(4096 + 512) + b"records", bytes(4096) + b"a block"


class LeftBehind(unittest.TestCase):
    def left(self, files, why, number="5", forgives=("5",), shut=()):
        said = f"Upkeep failed: The folder databases/{number} stays, because {why}. No database on the list uses it now.\nStopping\nStopped\n"
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / number).mkdir()
            for name, contents in files.items():
                (Path(folder) / number / name).write_bytes(contents)
            return left_behind(said, Path(folder), set(forgives), set(shut))

    def test_logs_without_their_start_are_fine_after_a_lie(self):
        self.assertEqual(self.left({"log0": TORN}, LOGS.format("log0")), {"5"})
        self.assertEqual(self.left({"log1": TORN[4096:]}, LOGS.format("log1")), {"5"})
        self.assertEqual(self.left({"log1": TORN, "log0": TORN}, LOGS.format("log0, log1"), "12", ("3", "12")), {"12"})

    def test_a_data_file_without_its_start_is_fine_after_a_lie(self):
        self.assertEqual(self.left({"data": BLANK, "log0": b"", "lock": b""}, UNSURE.format("data")), {"5"})
        self.assertEqual(self.left({"data.new": BLANK}, UNSURE.format("data.new")), {"5"})

    def test_a_folder_that_lost_nothing_is_a_problem(self):
        for files, why in (({"log0": TORN}, LOGS.format("log0")), ({"data": BLANK}, UNSURE.format("data"))):
            for forgives in ((), ("6",), ("users", "55")):
                with self.assertRaisesRegex(Bad, "databases/5 stays with .*, and only"):
                    self.left(files, why, forgives=forgives)
            with self.assertRaisesRegex(Bad, "a database on the list uses it"):
                self.left(files, why, shut=("5",))

    def test_anything_but_the_logs_that_it_named_is_a_problem(self):
        for names in (["data", "log0"], ["log0", "log1"], ["log1"], ["log0", "lock"], []):
            with self.assertRaisesRegex(Bad, "it said that only log0 is left"):
                self.left(dict.fromkeys(names, TORN), LOGS.format("log0"))

    def test_a_file_that_has_its_start_is_a_problem(self):
        for files, why in (({"data": NOT_BLANK}, UNSURE.format("data")), ({"data": b""}, UNSURE.format("data")), ({"data": bytes(9000)}, UNSURE.format("data")),
                           ({"log0": NOT_TORN}, LOGS.format("log0")), ({"log0": bytes(9000)}, LOGS.format("log0")),
                           ({"log0": TORN, "log1": NOT_TORN}, LOGS.format("log0, log1"))):
            with self.assertRaisesRegex(Bad, "and that has its start"):
                self.left(files, why)
        with self.assertRaisesRegex(Bad, "it can't be sure of data in"):
            self.left({"log0": b""}, UNSURE.format("data"))

    def test_a_folder_that_stays_for_another_reason_is_not_forgiven_here(self):
        for why in (*map(LOGS.format, ("data", "data, log0", "log0, notes.txt", "log0 and 1 more", "log00")), UNSURE.format("log0"), "another program has that database open"):
            self.assertEqual(self.left({"data": BLANK}, why), set())
        self.assertEqual(left_behind("Stopping\nStopped\n", Path("/nowhere"), set(), set()), set())


if __name__ == "__main__":
    unittest.main()
