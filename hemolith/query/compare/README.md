# Checking the parser against something else

`hemolith/query/compare_tests.blood` checks Hemolith's parser with the cases in this folder. None of the expected answers comes from Hemolith. `blood test` runs them.

To make and check a bigger, fresh set:

```
python3 hemolith/query/compare/cases.py run --count 60000 --seed 7
```

That takes a few seconds and leaves nothing behind. To remake the committed files, use `cases.py write`. It always writes the same cases.

## What's here

| File | What it holds |
| --- | --- |
| `grammar.py` | The Python parser from the trial that settled how the language reads. It's an unchanged copy, so it's a second opinion rather than a translation of Hemolith's parser. |
| `corpus.txt` | The queries people and models wrote in that trial, one on each line. |
| `reads.txt` | A query on each line, with the tree it should give, or `!` if it should be refused. |
| `headings.txt` | A query, its tree and what each of its columns is called, or `!` if two are called the same. `cases.py` works that out from where it put each column. Some count rows under another name, as in `count(a as b where b.c)`. `grammar.py` can't read those, so the trees come from the rules alone. |
| `structure.txt` | A `create`, `alter` or `drop`, and the tree it was made from. `grammar.py` has none of these, so they come from the rules alone. |
| `deep.txt` | A request with an expression that's as deep as Hemolith allows, or just over. It has the tree or `!`, and how many levels the expression has. The deep part goes through every place that can hold an expression. |
| `values.txt` | An expression, and what SQLite makes of it for five rows. Some values are missing. |
| `literals.txt` | A number, date, time, timestamp, JSON, bytes or row ID, and what Python makes of it. |
| `mended.txt` | An expression with one thing that SQLite reads and Hemolith refuses, such as `a == b` or `(a < b) is true`, and what SQLite makes of it for five rows. |
| `cases.py` | Makes the seven files above. |
| `neutral.py` | Writes `grammar.py`'s tree in the same plain form as `neutral_tests.blood`. |

`reads.txt` has three kinds of line:

- `corpus` queries come from `corpus.txt`.
- `made` queries come from the language's rules. `cases.py` builds the tree first and the text from it, then checks that `grammar.py` agrees. Hemolith has to read every one.
- `damaged` queries are made queries with a few words lost, repeated, swapped or replaced. Most should be refused.

## Whether corrections are safe

When a request is wrong, Hemolith may offer a correction that can be put in as it is. People will paste those in, so each one has to mean what they meant. Four tests check that:

- **SQLite gives the same answers.** A corrected line of `mended.txt` has to give what SQLite gives for the original.
- **A mistyped request goes back to what it was.** The test takes good requests and leaves out a keyword, swaps two letters, puts a name in double quotes, and so on. If Hemolith offers a correction, it has to give the original request.
- **A bracket is only taken out if nothing else could be meant.** The test puts an extra `)` everywhere it can. Then it tries every other bracket that could be the wrong one, and every place where a `(` could be missing.
- **A word that doesn't belong is the only thing that changes.** The test puts words from other databases into good requests, as in `from only Shipment`. A correction has to give the good request back, or put something in place of the extra word.

If a kind of correction can't pass, Hemolith doesn't offer it. The message still says what's wrong.

## Where Hemolith and the trial differ

Hemolith settled a few rules after the trial. The test allows only these differences, and fails on any other.

Hemolith refuses these, and `grammar.py` reads them:

| What | Why |
| --- | --- |
| `a < b < c`, `a = b is null` | Comparisons don't chain. |
| `a = not b` | `not` needs brackets after a tighter operator. |
| `a = null` | Nothing equals a missing value. `is null` asks the question. |
| `a <> b` | It's written `!=`. |
| `limit a + 1`, `offset -1`, `paths(T, 0)` | They take a whole number or a parameter. |
| `sum(*)`, `sum(distinct a)`, `avg(distinct a)`, `list(all a from b)`, `exists(a limit 1)` | They have no useful meaning. |
| `(a + b).c` | A dot only follows a field or `one(...)`. |
| `select from from a` | Reserved words are never names. |
| `007`, `1a` | Numbers don't start with 0 or run into a word. |
| `select b.a, a` | Two columns can't have the same heading. |
| `count(* from paths(T, 2))` | A graph source only works in the main `from`. |

Hemolith reads these, and `grammar.py` refuses them:

| What | Why |
| --- | --- |
| `create`, `alter` and `drop` | The trial left them out. |
| `now()` | It was added later. |
| `1.50`, `1e3` | The trial only had whole numbers. |
| `count(a as b where c)` | The trial needed `count(* from a as b where c)`. |
| `update one set a = 1` | The table is called `one`. The trial always took `one` as the keyword. |

`neutral.py` smooths over one more. Hemolith reads `(a).b` as `a.b`, and the trial left that to a later step.

One small thing doesn't show in the plain form. Hemolith reads `-5` as the number -5 and `-(5)` as 5 made negative. `grammar.py` can't tell them apart, so both are written `(- 5)`. A test in `tree_tests.blood` checks that difference.

`../cases` holds more trees, and what the parser says about each kind of mistake. Those were written by hand.
