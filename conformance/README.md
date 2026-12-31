# Conformance

This folder checks that Hemolith gives the right answers. It holds questions with answers worked out by hand, and a second, slow implementation of the language in plain Python. If the two disagree, one of them is wrong, or the design isn't clear.

It needs Python 3.13 and nothing else. The Postgres checks also need Docker. Each run starts a container of its own, with no network and a name like `hemolith-conformance-2a69b32f7d2b`. It goes away when the run ends, even if the run fails or is stopped, so two runs can't get in each other's way.

## The six commands

Run them from the top of the repo.

| Command | What it does |
| --- | --- |
| `python3 conformance/run.py` | Asks every question and compares the answers. |
| `python3 conformance/check_sql.py` | Runs the SQL written beside a question on SQLite and Postgres, to check the expected answer itself. |
| `python3 conformance/generate.py --against sqlite` | Makes random tables, rows and requests, and looks for two answers that differ. `postgres` works too. |
| `python3 conformance/changes.py --against postgres` | Does the same for changes to the structure. Each case mixes `alter table` and its relatives with inserts, updates, deletes and reads, then compares every row. |
| `python3 conformance/mutants.py` | Plants one mistake at a time in a copy of the reference, and fails if no question notices. |
| `python3 -m unittest discover -s conformance/tests -t .` | Tests the tools themselves. |

All but the last have `--help`. `generate.py` and `changes.py` make the same cases every time, so give them another `--seed` for new ones. You can run several seeds at once against Postgres. To save starting a container each time, use `--keep`. Those runs share one called `hemolith-conformance`, and leave it running. Remove it with `docker rm -f -v hemolith-conformance` once nobody else is using it.

The unit tests can also run a file at a time, side by side. This runs four at once, and fails if any of them does:

```sh
printf '%s\n' conformance/tests/test_*.py | xargs -P 4 -n 1 python3 -m unittest
```

## Checking a Blood program

Give any of these a command that starts your program:

```sh
python3 conformance/run.py --target "path/to/program" --allow-not-built
python3 conformance/generate.py --against "path/to/program" --count 2000
python3 conformance/changes.py --against "path/to/program"
```

The program reads one JSON object per line and writes one back. [format.md](format.md) has the three messages it needs to answer: `open`, `ask` and `dump`. It can answer `not_built` for a part of the language it doesn't have yet. `--allow-not-built` counts those instead of failing. `changes.py` always counts them, and prints how many. For now it also has `--allow-unsupported`, which does the same with `unsupported` unless the reference says it too. Hemolith needs that until a query can read through a reference to several tables, and then the option should go. If it has other names for its errors, `--codes` takes a file that [translates them](format.md#error-codes).

If the program crashes or hangs, that question fails and the next one starts a fresh copy. When `generate.py` or `changes.py` finds a difference, it cuts the case down and prints it as a question. If two rows fail in different ways, your program can report either, so they only count those. The questions check that each code is right. If your program has several codes for one of ours, a file called `refusals.json` says [which one each refusal gets](format.md#error-codes).

### Over HTTP

[over_http.py](../hemolith/program/checks/over_http.py) puts the questions to a real server. [questions.py](../hemolith/program/checks/questions.py) builds the server and runs all of them, a few files at once:

```sh
python3 hemolith/program/checks/questions.py
```

A server can't say which end of a two-way link was saved first, so either order counts as right there.

## Changes to a structure

`changes.py` ends with a table. It says how often each kind of change worked, was refused because of the rows, was refused for its words, and was skipped. A run of 1000 cases or more fails if a kind never worked or was never refused, because then it hasn't been checked. Fewer cases only say so.

Without `--against`, it checks the reference against itself. The same requests have to give the same answers in three other ways: with the rows stored in another order, in a new database made with the finished structure, and with a list's changes sent one by one.

### When a request is refused

Each refused request that `changes.py` makes has one thing wrong with it. So your program has to refuse the same change or statement as the reference, for the same reason and with the same rows. It uses the `line` and `column` in your error to find the change. What's only asked once a list ends can point at any change in that list.

A statement about rows can break several rules at once, and then either reason is right. A second one only counts if the reference finds it too once it lets the first one go.

This comparison can't notice:

- **The wrong change in an error with no place.** It only compares the code and the rows then, and prints how many of those there were and which codes they had. Hemolith gives no place if a row breaks a rule, or if a list of several changes isn't allowed as a whole.
- **A place that's wrong within the right change**, and anything wrong in a message.
- **The wrong one of your own codes, if both mean the same here.** In a starting value, `bad_default` and `bad_date` are both `bad_rule`. Only the questions can tell them apart.
- **Which comes first if one change has two mistakes in its words.** No rule says. The maker avoids those requests, and if one turns up, it's printed as a difference.

### Postgres

Postgres makes the same changes with real `alter table` commands. It does some things differently on purpose:

| In Hemolith | In Postgres | What `changes.py` does |
| --- | --- | --- |
| A value has to fit its new type exactly. | It rounds, as in `1.50` to `2`. | Asks Postgres which rows wouldn't fit exactly, and compares those with `misfits`. Then it converts the rest. |
| A list is judged by where it ends up. | Each command is judged by itself. | Drops the rules of each table the list touches, moves the values, then adds the rules the list ends with. |
| A unique rule can wait until the request ends, even if its table changes on the way. | It looks at the rule before it changes the table. | Runs the request again without its unique rules. It asks for clashes at the moments Hemolith should look, and adds the rules at the end. |
| A refusal lists the rows in the way. | It names one at most. | Asks for every one of them before it adds the rule. |
| Losing data waits for `with data`. | It drops a field or a table without asking. | Asks first whether the table has rows, or the field has something in it. |
| An enum can lose a choice, and changes type by its text. | An enum type can't lose one. | Keeps the choice as text, with a check. |
| A reference can point at several tables. | A foreign key has one table. | Uses two columns, the table and the ID, with no foreign key. |
| `between a and b` is one pair in either order. | There's nothing like it. | Uses a unique index on the smaller ID and the larger one. |

It skips these, and prints how many there were and which kinds of change were in them:

- **A request that's refused for its words**, such as an unknown field. Postgres has its own rules for those.
- **A change that Postgres has nothing like**: ways back, `named by`, the ends of a link, and the names of enum types. They change no rows. The rest of the request still runs.
- **A default that doesn't fit its new type.** Postgres would round it.
- **Arithmetic that Hemolith refuses.** Postgres rounds, carries on with more digits, or gives another error.
- **A refused read, update, insert or delete**, unless Postgres refuses it for the same reason. It can check a plain insert, and a delete that a link blocks. If it gives another reason that a row can be refused for, both can be right, so that's skipped. Any other error from Postgres counts as a difference.
- **Two names that only differ in their capitals.** Postgres gets every name in small letters.
- **An insert with a whole number that's too big for an `int`**, into a decimal or a float field. Postgres takes it.
- **An ID that a deleted row had.** Postgres lets another row use it.
- **A missing row, or a blocked delete, behind a reference to several tables.** There's no foreign key to notice.
- **`set on delete` on a reference to several tables.** There's no foreign key to follow it. If one of these references could be in a delete's way, even one with no rows, the delete is copied from the reference. So a `set on delete` earlier in that request counts as skipped too, whatever it's on.
- **A link that's only right once the request ends.** Postgres looks at its links before it changes a table, and the reference can't say what the rows are halfway.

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
- **That random changes are right.** SQL only checks reads. In `generate.py`, a random insert, update or delete is checked against another program, and against itself with its rows stored in another order. `changes.py` compares every row with Postgres, but it takes the new values of an insert or update from the reference. Only the defaults are Postgres's own. The written questions cover the rules.
- **Everything SQL does differently.** SQLite has no exact decimals and Postgres can't hold a NUL. `generate.py` and `changes.py` skip those cases and print how many.
- **How SQL would split text into words.** It has its own rules, so only the written questions and another program check `matches`, `matches_all` and `score`. SQL does check distances. It has no rule about which of two tied rows comes first, so it can't check that part. `generate.py` prints how many answers had such rows.
- **Which of two scores is bigger, if they're only just apart.** Two right programs can put those rows in different orders. `generate.py` works out every order that some last digits would give, accepts only those, and prints how many answers had more than one. It checks each list in an answer by itself, so it would miss two lists that put the same two rows in opposite orders.
- **Ties between numbers that have to be rounded.** If the reference works out exactly the same score for two rows, `generate.py` expects every program to find a tie. That only works because it puts small numbers such as 1.5 in its vectors, so their sums are exact. With a number such as 2⁻⁵⁴, one right program could find a tie where another doesn't.
- **An extra check that couldn't run.** `generate.py` also asks each request with its rows stored in another order, and with its `where` split in three. If the reference refuses those, it prints how many answers went without.
- **Which code is right for a change that's refused for its words.** `changes.py` only checks that its own two models agree on the structure, and that your program gives a code with the same meaning. The written questions check the exact code, and `mutants.py` checks the questions.
