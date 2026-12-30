# Conformance

This folder checks that Hemolith gives the right answers. It holds questions with answers worked out by hand, and a second, slow implementation of the language in plain Python. If the two disagree, one of them is wrong, or the design isn't clear.

It needs Python 3.13 and nothing else. The Postgres checks also need Docker. They start a container called `slice10-postgres` with no network, and remove it when they finish.

## The five commands

Run them from the top of the repo.

| Command | What it does |
| --- | --- |
| `python3 conformance/run.py` | Asks every question and compares the answers. |
| `python3 conformance/check_sql.py` | Runs the SQL written beside a question on SQLite and Postgres, to check the expected answer itself. |
| `python3 conformance/generate.py --against sqlite` | Makes random tables, rows and requests, and looks for two answers that differ. `postgres` works too. |
| `python3 conformance/mutants.py` | Plants one mistake at a time in a copy of the reference, and fails if no question notices. |
| `python3 -m unittest discover -s conformance/tests -t .` | Tests the tools themselves. |

Each has `--help`. To run several seeds of `generate.py` at once against Postgres, start each with `--keep` so they share the container, then remove it with `docker rm -f -v slice10-postgres`.

## Checking a Blood program

Give any of these a command that starts your program:

```sh
python3 conformance/run.py --target "path/to/program" --allow-not-built
python3 conformance/generate.py --against "path/to/program" --count 2000
```

The program reads one JSON object per line and writes one back. [format.md](format.md) has the three messages it needs to answer: `open`, `ask` and `dump`. It can answer `not_built` for a part of the language it doesn't have yet. `--allow-not-built` counts those instead of failing.

If the program crashes or hangs, that question fails and the next one starts a fresh copy. When `generate.py` finds a difference, it cuts the case down and prints it as a question.

### Over HTTP

There's no HTTP target yet. A small program between the two could do it without any special server commands:

- **`open`**: make a new database, send the `create table` text, then insert the rows. Pass values as parameters and set each `id`. Send every row in one request, so rows that point at each other can go in together.
- **`ask`**: pass the text and parameters straight through.
- **`dump`**: select every field of every table, in the format's own forms. A two-way link needs `paths(Knows, 1)` to read its ends, and a reference to several tables has to be matched against each table, because neither can be read directly.

## Adding a question

Put it in a file in `questions/`. Its rows can go in the question, or in `data/` to share them.

```text
=== Parcels with nothing scanned
why: Parcel 2 has no scans. Parcels 1 and 3 have one each.
data: parcels
reading: own-names-first
--- ask
select number from Parcel where not exists(scans) order by number
--- answer
{"number": "int"}
[2]
```

- **Work the answer out yourself.** Write how in `why:`. Don't paste what a program printed, even this one.
- Name anything from [readings.md](readings.md) that the answer depends on.
- Add `--- sql` if SQL can answer the same question. Then `check_sql.py` checks your answer too.
- After a change, `--- after` lists every row that's different. The runner fails if anything else moved.

[format.md](format.md) has the rest. A question from `generate.py` has an empty `why:`, and the runner refuses it until you fill that in.

## What it can't tell you

- **Whether the design is right.** It checks one reading of it. [readings.md](readings.md) lists the choices nobody has decided yet.
- **Anything about saving, crashes, or two requests at once.** The reference runs one request at a time and keeps everything in memory.
- **Anything about speed.** The reference tries every route one by one, and stops with `work_limit` after a million steps. A better engine will answer some of those.
- **That random changes are right.** SQL only checks reads. A random insert, update or delete is checked against another program, and against itself with its rows stored in another order. The written questions cover the rules.
- **Everything SQL does differently.** SQLite has no exact decimals and Postgres can't hold a NUL. `generate.py` skips those cases and prints how many.
