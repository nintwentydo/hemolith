"""Tests that each run gets a Postgres container of its own, and removes nobody else's. A small script stands in for Docker."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conformance.databases import SHARED, Postgres, SqlError

DOCKER = r"""#!/bin/sh
echo "$@" >> "$ASKED"
case "$1 $FAIL" in
inspect*) test -e "$ASKED.shared"; exit ;;
run*) touch "$ASKED.shared" ;;
create*nothing) echo "no such image" >&2; exit 1 ;;
start*) cat; echo "stopped $3" >> "$ASKED" ;;
esac
case "$*" in
*pg_isready*) test -z "$FAIL" ;;
*psql*) while read -r one mark rest; do case "$rest" in ":ERROR"*) echo; echo "$mark false" ;; esac; done ;;
esac
"""


class Containers(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (folder / "docker").write_text(DOCKER)
        (folder / "docker").chmod(0o755)
        self.asked = folder / "asked"
        self.enterContext(mock.patch.dict(os.environ, {"PATH": f"{folder}:{os.environ['PATH']}", "ASKED": str(self.asked), "FAIL": ""}))

    def said(self, word):
        return [line.split() for line in self.asked.read_text().splitlines() if line.startswith(word)]

    def test_two_runs_have_a_container_each(self):
        one, two = Postgres(), Postgres()
        self.assertEqual(len({one.container, two.container, SHARED}), 3)
        one.close()
        self.assertEqual(self.said("rm"), [["rm", "-f", "-v", one.container]])
        self.assertIsNone(two.holding.poll())       # Still held open.
        two.send("select 1")
        two.close()
        self.assertEqual(self.said("rm")[1:], [["rm", "-f", "-v", two.container]])
        self.assertEqual(self.said("run"), [])

    def test_none_can_be_reached_from_outside(self):
        Postgres().close()
        Postgres(keep=True).close()
        for (made,) in (self.said("create"), self.said("run")):
            self.assertIn("--network none", " ".join(made))
            self.assertNotIn("-p", made)

    def test_the_shared_one_stays(self):
        for _ in range(2):
            engine = Postgres(keep=True)
            self.assertEqual(engine.container, SHARED)
            engine.close()
        self.assertEqual(len(self.said("run")), 1)
        self.assertEqual(self.said("rm") + self.said("create"), [])

    def test_a_run_that_cannot_start_leaves_nothing(self):
        for why, said in (("nothing", "no such image"), ("never ready", "30 seconds")):
            with mock.patch.dict(os.environ, {"FAIL": why}), mock.patch("conformance.databases.time.sleep"), \
                    self.assertRaisesRegex(SqlError, said):
                Postgres()
            self.assertEqual(self.said("rm")[-1][-1], self.said("create")[-1][self.said("create")[-1].index("--name") + 1])

    def test_an_interrupted_start_leaves_nothing(self):
        with mock.patch("conformance.databases.time.sleep", side_effect=KeyboardInterrupt), mock.patch.dict(os.environ, {"FAIL": "never ready"}), \
                self.assertRaises(KeyboardInterrupt):
            Postgres()
        self.assertEqual(len(self.said("rm")), 1)

    def test_a_killed_run_lets_go(self):
        """Nothing runs `close` then. The container's input still ends, and that's what stops it."""
        subprocess.run(["python3", "-c", "import os, signal; from conformance.databases import Postgres; Postgres(); os.kill(os.getpid(), signal.SIGKILL)"])
        for _ in range(100):
            if self.said("stopped"):
                break
            subprocess.run(["sleep", "0.05"])
        self.assertEqual(self.said("rm"), [])
        self.assertEqual(self.said("stopped")[0][1], self.said("create")[0][self.said("create")[0].index("--name") + 1])


if __name__ == "__main__":
    unittest.main()
