"""The SQL check has to notice a wrong expected answer. It uses SQLite, so it needs no container."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from conformance import check_sql
from conformance.databases import decode, split_statements, tables_from
from conformance.to_sql import translate

SAMPLE = Path(__file__).resolve().parent / "sample"


def checker(folder=SAMPLE):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = check_sql.main(["--folder", str(folder), "--database", "sqlite"])
    return code, out.getvalue()


class CheckSql(unittest.TestCase):
    def test_sample(self):
        code, out = checker()
        self.assertEqual(code, 0, out)
        self.assertIn("2 answers agreed", out)

    def changed(self, old, new):
        with tempfile.TemporaryDirectory() as folder:
            for path in SAMPLE.rglob("*.*"):
                to = Path(folder) / path.relative_to(SAMPLE)
                to.parent.mkdir(exist_ok=True)
                to.write_text(path.read_text().replace(old, new) if path.name == "basics.txt" else path.read_text())
            return checker(folder)

    def test_wrong_answers_are_noticed(self):
        for old, new in [("[1200]", "[1201]"), ("[1200]", "[null]"), ('["A", 500]\n["A", 500]', '["A", 500]'),
                         ("where exists (select 1", "where not exists (select 1"), ("select sum(cost) from parcel", "selec")]:
            with self.subTest(old=old, new=new):
                code, out = self.changed(old, new)
                self.assertEqual(code, 1, out)
                self.assertIn("1 differed", out)

    def test_no_sql_is_a_failure(self):
        code, out = self.changed("--- sql\n", "--- postgres\n")
        self.assertEqual(code, 1, out)

    def test_decimals_are_skipped(self):
        code, out = self.changed("select sum(cost) from parcel p", "select sum(cost) + 0 * min(p.weight) from parcel p")
        self.assertIn("1 because SQLite has no exact decimals", out)

    def test_values(self):
        for type, raw, wanted in [
            ("boolean", 1, True), ("boolean", "f", False), ("int", "9223372036854775807", "9223372036854775807"),
            ("int", 1.0, 1.0), ("int", True, True), ("decimal(2)", "12.5", "12.50"), ("decimal(2)", "12.505", "12.505"),
            ("decimal(2)", 12.5, 12.5), ("decimal", "3.500", "3.5"), ("decimal", "100", "100"), ("decimal(2)", "-0.5", "-0.50"),
            ("timestamp", "2026-01-01 00:00:00.5+00", "2026-01-01T00:00:00.5Z"), ("bytes", b"\0\xff", "00ff"),
            ("list(boolean, decimal(1))", "[[1, 2.50]]", [[True, "2.5"]]), ("list(int)", "{1,2}", [1, 2]), ("list(int)", "[]", []),
        ]:
            with self.subTest(type=type, raw=raw):
                self.assertEqual(repr(decode(type, raw)), repr(wanted))

    def test_leading_zeros(self):
        zeros = "0" * 5000
        translate(f"select name from W limit -{zeros}", {}, tables_from("create table W (name text)"), "sqlite")
        tables = tables_from(f"create table T (n int, d decimal({zeros}2))")
        self.assertEqual(tables["T"].fields["d"], ("decimal", 2))
        query = translate(f"select {zeros}1 as a from T where n = $n limit {zeros}3 offset $n", {"n": zeros + "2"}, tables, "sqlite")
        self.assertIn("limit 3 offset 2", query.sql)
        self.assertLess(len(query.sql), 300)

    def test_statements(self):
        self.assertEqual(split_statements("a ';' ; -- b;\nc \";\";"), ["a ';'", 'c ";"'])


if __name__ == "__main__":
    unittest.main()
