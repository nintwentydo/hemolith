# Conformance

This folder checks that Hemolith gives the right answers. It holds questions with answers worked out by hand, and a second, slow implementation of the language in plain Python. If the two disagree, one of them is wrong, or the design isn't clear.

It needs Python 3.13 and nothing else. The Postgres checks also need Docker. Each run starts a container of its own, with no network and a name like `hemolith-conformance-2a69b32f7d2b`. It goes away when the run ends, even if the run fails or is stopped, so two runs can't get in each other's way.

## The five commands

Run them from the top of the repo.

| Command | What it does |
| --- | --- |
| `python3 conformance/run.py` | Asks every question and compares the answers. |
| `python3 conformance/check_sql.py` | Runs the SQL written beside a question on SQLite and Postgres, to check the expected answer itself. |
| `python3 conformance/generate.py --against sqlite` | Makes random tables, rows and requests, and looks for two answers that differ. `postgres` works too. |
| `python3 conformance/mutants.py` | Plants one mistake at a time in a copy of the reference, and fails if no question notices. |
| `python3 -m unittest discover -s conformance/tests -t .` | Tests the tools themselves. |

The first four have `--help`. `generate.py` makes the same cases every time, so give it another `--seed` for new ones. You can run several seeds at once against Postgres. To save starting a container each time, use `--keep`. Those runs share one called `hemolith-conformance`, and leave it running. Remove it with `docker rm -f -v hemolith-conformance` once nobody else is using it.

The unit tests can also run a file at a time, side by side. This runs four at once, and fails if any of them does:

```sh
printf '%s\n' conformance/tests/test_*.py | xargs -P 4 -n 1 python3 -m unittest
```

## Checking a Blood program

Give either of these a command that starts your program:

```sh
python3 conformance/run.py --target "path/to/program" --allow-not-built
python3 conformance/generate.py --against "path/to/program" --count 2000
```

The program reads one JSON object per line and writes one back. [format.md](format.md) has the three messages it needs to answer: `open`, `ask` and `dump`. It can answer `not_built` for a part of the language it doesn't have yet. `--allow-not-built` counts those instead of failing. If it has other names for its errors, `--codes` takes a file that [translates them](format.md#error-codes).

If the program crashes or hangs, that question fails and the next one starts a fresh copy. When `generate.py` finds a difference, it cuts the case down and prints it as a question. If two rows fail in different ways, your program can report either, so `generate.py` only counts those. The questions check that each code is right.

### Over HTTP

[over_http.py](../hemolith/program/checks/over_http.py) puts the questions to a real server. [questions.py](../hemolith/program/checks/questions.py) builds the server and runs all of them, a few files at once:

```sh
python3 hemolith/program/checks/questions.py
```

A server can't say which end of a two-way link was saved first, so either order counts as right there.

## Adding a question

Put it in a file in `questions/`. To share tables and rows between questions, put them in `data/` and name them with `data:`.

```text
=== Parcels with nothing scanned
why: Parcel 1 has a scan and parcel 2 has none.
--- schema
create table Parcel (number int unique);
create table Scan (parcel references Parcel inverse scans, place text)
--- rows
table Parcel number
p1 [1]
p2 [2]
table Scan parcel place
s1 ["@p1", "Perth"]
--- ask
select number from Parcel where not exists(scans) order by number
--- answer
{"number": "int"}
[2]
```

- **Work the answer out yourself.** Write how in `why:`. Don't paste what a program printed, even this one.
- If the answer depends on something in [readings.md](readings.md), name it, as in `reading: own-names-first`.
- Add `--- sql` if SQL can answer the same question. Then `check_sql.py` checks your answer too.
- If a number comes from `score` or `distance`, make its column `float~`. Then a program can be a hair out in the last digits. [format.md](format.md) has the limit. Give the number to 17 digits, and say in `why:` how you got it.
- After a change, `--- after` lists every row that's different. The runner fails if anything else moved.

[format.md](format.md) has the rest. A question from `generate.py` has an empty `why:`, and the runner refuses it until you fill that in.

## What it can't tell you

- **Whether the design is right.** It checks one reading of it. [readings.md](readings.md) lists the choices nobody has decided yet.
- **Anything about saving, crashes, or two requests at once.** The reference runs one request at a time and keeps everything in memory.
- **Anything about speed.** The reference tries every route one by one, and stops with `work_limit` after a million steps. A better engine will answer some of those, and `generate.py` counts them on a line of their own.
- **That random changes are right.** SQL only checks reads. A random insert, update or delete is checked against another program, and against itself with its rows stored in another order. The written questions cover the rules.
- **Everything SQL does differently.** SQLite has no exact decimals and Postgres can't hold a NUL. `generate.py` skips those cases and prints how many.
- **How SQL would split text into words.** It has its own rules, so only the written questions and another program check `matches`, `matches_all` and `score`. SQL does check distances. It has no rule about which of two tied rows comes first, so it can't check that part. `generate.py` prints how many answers had such rows.
- **Which of two scores is bigger, if they're only just apart.** Two right programs can put those rows in different orders. `generate.py` works out every order that some last digits would give, accepts only those, and prints how many answers had more than one. It checks each list in an answer by itself, so it would miss two lists that put the same two rows in opposite orders.
- **Ties between numbers that have to be rounded.** If the reference works out exactly the same score for two rows, `generate.py` expects every program to find a tie. That only works because it puts small numbers such as 1.5 in its vectors, so their sums are exact. With a number such as 2⁻⁵⁴, one right program could find a tie where another doesn't.
- **An extra check that couldn't run.** `generate.py` also asks each request with its rows stored in another order, and with its `where` split in three. If the reference refuses those, it prints how many answers went without.
