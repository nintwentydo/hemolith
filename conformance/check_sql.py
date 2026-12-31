"""Runs the SQL beside each question on SQLite and Postgres, and compares it with the same expected answer.

python3 conformance/check_sql.py
"""
import argparse
import re
import sys
from collections import Counter
from pathlib import Path

if __package__ in (None, ""):
    sys.path[0] = str(Path(__file__).resolve().parents[1])

from conformance.compare import difference, exact_type  # noqa: E402
from conformance.databases import Postgres, SQLite, SqlError, decode, tables_from  # noqa: E402
from conformance.reader import Reader  # noqa: E402
from conformance.run import HERE, choose, indent  # noqa: E402


class Skip(Exception):
    """A question this database can't be asked. The reason is counted and printed."""


def needs_decimals(question, step, sql):
    """SQLite has no exact decimals. This is true if the answer has one or the SQL names a field that is one."""
    if any("decimal" in kind for _, kind in step.columns or ()):
        return True
    names = {f.name.lower() for table in question.data.schema.tables.values() for f in table.fields.values()
             if f.type.name == "decimal"}
    return bool(names & set(re.findall(r"\w+", sql.lower())))


def check(question, engine):
    """Gives the number of answers that agreed. Raises Skip, or SqlError with what went wrong."""
    own = engine.name.lower()
    if not any(own in s.sql or "sql" in s.sql for s in question.steps):
        return 0
    engine.load(id(question.data), tables_from(question.data.schema_text), question.data.rows)
    engine.begin()
    agreed, behind = 0, False
    try:
        for step in question.steps:
            sql = step.sql.get(own) or step.sql.get("sql")
            if sql is None:
                behind = behind or bool(step.after)
                continue
            if behind:
                raise Skip("an earlier change in the question has no SQL")
            if step.code:
                raise Skip("the question expects a refusal")
            if own == "sqlite" and own not in step.sql and needs_decimals(question, step, sql):
                raise Skip("SQLite has no exact decimals")
            rows = engine.run(sql)
            if step.columns is None:
                continue
            if rows is None:
                raise SqlError("The SQL gave no rows. It has to end in a select.")
            types = [exact_type(kind) for _, kind in step.columns]
            if any(len(r) != len(types) for r in rows):
                raise SqlError(f"The SQL gave {len(rows[0])} columns, and the answer has {len(types)}.")
            rows = [[decode(k, v) for k, v in zip(types, r)] for r in rows]
            problem = difference(step.columns, step.rows, {"columns": [[h, k] for (h, _), k in zip(step.columns, types)], "rows": rows})
            if problem:
                raise SqlError(problem)
            agreed += 1
    finally:
        engine.end()
    return agreed


def main(args=None):
    parser = argparse.ArgumentParser(description="Check the expected answers with SQLite and Postgres.")
    parser.add_argument("--only", metavar="TEXT", help="only questions with this in the title")
    parser.add_argument("--reading", metavar="NAME", help="only questions that depend on this reading")
    parser.add_argument("--file", metavar="NAME", help="only questions in this file")
    parser.add_argument("--folder", default=HERE, help="where questions/ and data/ are")
    parser.add_argument("--database", choices=("sqlite", "postgres"), help="only this one")
    parser.add_argument("--keep", action="store_true", help="use the shared Postgres container, and leave it running")
    options = parser.parse_args(args)
    questions, problems = Reader(options.folder).read_all()
    if problems:
        print("\n\n".join(problems) + f"\n\n{len(problems)} questions are written wrongly. Nothing was run.")
        return 1
    questions = choose(questions, options)
    bad = False
    for make in (SQLite, lambda: Postgres(options.keep)):
        if options.database and options.database != ("sqlite" if make is SQLite else "postgres"):
            continue
        try:
            engine = make()
        except (SqlError, OSError) as error:
            print(f"Couldn't start a database. {error}")
            return 1
        agreed, differed, skipped = 0, 0, Counter()
        try:
            for q in questions:
                try:
                    agreed += check(q, engine)
                except Skip as why:
                    skipped[str(why)] += 1
                except SqlError as error:
                    differed += 1
                    print(f"✗ {engine.name} disagrees about {q.title}\n  {q.file}:{q.line}\n\n{indent(str(error))}\n")
        finally:
            engine.close()
        print(f"{engine.name}: {agreed} answers agreed, {differed} differed, {skipped.total()} questions skipped")
        for why, count in skipped.most_common():
            print(f"  {count} because {why}")
        bad = bad or differed or not agreed
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
