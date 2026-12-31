# Running requests

This package takes a request that has been parsed, checks it against the structure of
the database, chooses how to run it, and runs it. The result is the whole answer or
one error. It's never part of an answer.

It never touches a file. Rows come and go through two services, `Rows` and `Changes`,
which are in `services.blood`. Each kind of storage gives them a layer.
`Tables.InMemory` is one, for tests.

## Run a request

| Call | For |
| --- | --- |
| `read_request` | a request made only of `select`s |
| `change_request` | a request that changes something |
| `change_request_once` | the same, with an ID, so that sending it again doesn't repeat it |

`changes_anything` says which kind a request is.

```blood
let request = hemolith.query.parse(text)?
let q = Question { request, text, params, now, limits, stop }
let answer = read_request(q, mut known, may)?
for row in 0..answer.row_count() { show(answer.cell(row, 0)) }
```

- `known` is the structure you used last. Start with `Structure.unknown()`. Every call
  brings it up to date first.
- `may` says what the login can do. It's asked about every table, for each request.
- `params` are the values for each `$name`. If you know a value's type, use
  `Param.Exact`, `Param.Choice` or `Param.Row`. If all you have is an object that could
  be a row or JSON, use `Param.RowOrJson`. It's JSON in a JSON field, and a row
  everywhere else.
- `Ready.explain` says in words how a request will run.

If you want to keep the check apart from the run, use `check`, then `read` or `change`.

## What you can count on

- **Changes happen together or not at all.** The reply is made before the save. If
  `encode` can't make it, nothing is changed.
- **`maybe_done` says whether anyone knows what this try did.** If it's false, this try
  changed nothing. If it's true, the save may or may not have worked. It says nothing about
  an earlier try with the same ID. If you never heard how that one went, keep the ID and send
  it again.
- **A write with an ID gets its first reply again, even if that was a refusal.** Going
  over the limit on work, memory or rows is a refusal too, so after that the app needs
  a new ID. Running out of time, being stopped and a failure of the storage aren't.
  Those are never saved, so the same ID can still work.
- **A hidden table looks like one that doesn't exist.** The code and the words are the
  same, so an error can't tell a login what it isn't allowed to know.
  A request is only checked as its own login sees it, so a refusal takes as long either way.
  A hidden table's name and rows never count towards the limits, because a request right at
  the edge of one would give them away.
- **A login that can change a table can find out how long its rows are**, even if it can't
  read them. Rows count towards the limits, and one that gets too long is refused.
- **A plan never changes an answer.** `check_plainly` makes a request that looks at
  every row and takes no shortcuts. Its answers are the same, in the order that the
  request asks for. Rows that tie can come in any order, unless they tie on a score or
  a distance in a plain table. Without `order by`, all of them can come in any order.
  `check_warily` takes the shortcuts, but gives each one up as soon as it can, and
  `check_stubbornly` sticks to every one. All three are for tests.
- **`error.code()` never changes.** The message can.

## Shortcuts

Nobody has to ask for these. `Ready.explain` says which ones a request gets.

- **A condition on another table can come first.** For
  `Post where author.name = 'a'`, it finds the author, then reads only their posts. It
  works through `exists` too, so friends of friends starts from the friends.
- **Two rows that are both known.** For `exists(friends where id = $them)`, it wants
  the links between two people. It reads both people's links side by side, and stops when
  the shorter list ends.
- **The start of an order.** If an index gives rows in order of `at`, a request for the
  newest ten by `at, id` reads a few rows, sorts the ones that tie, and stops.
- **A page in order of ID.** With a `limit`, `where id > $last order by id` goes straight
  to that row and reads on from there, forwards or backwards. If a text index can find the
  rows of a search, that goes first.
- **The newest few of several groups.** For the newest posts by a person's friends, it
  reads the newest few of each friend and stops when no other post can be newer.
- **A list that's the same for every row** is read once and kept.
- **A walk of up to three steps** (`where hops <= 3`) never takes a fourth.
- **Counting routes by where they end.** People who share the most friends with you are
  `group by end` with `count(*)`, over thousands of routes. It counts them by row number,
  and only reads the people whose count is high enough to be in the answer.

Each one only chooses which rows to read. Every condition is still checked on every row,
so a shortcut can find a row too many without harm, but never one too few. These are easy
to get wrong:

- **A row past the limit can still refuse the request**, by dividing by zero for
  example. So nothing stops early unless no later row could refuse.
- **After a change in the same request, a reference can point at a row that isn't there.**
  Reading through it is refused, and a shortcut could miss that. So a step after a change
  has a second plan without those shortcuts, and `change.blood` decides which one runs:
  - An insert or an update looks up the rows it points at, if a later step has a shortcut
    to lose. If they're all there, the shortcuts stay.
  - A delete ends them if something still points at a row that it took. `Changes.delete` says
    so, because it has to look for that anyway.
    A row in a table that the login can't read doesn't count, or the work would say that it's
    there. Nothing that this login can ask goes through its links, so no answer depends on it.
  - A change to the structure always ends them, even if every row is there. Then the rows
    after it are read the slow way for nothing.
  - Once they've ended, they stay ended for the rest of the request.
  - Some loops have the same plan either way and still run slower while a reference could
    point at a missing row. `runs_slower` in `choose.blood` has to know about each of them,
    or nothing finds out that every row is there.
- **A unique rule only has to hold once the request ends.** Until then, two people can have
  a hundred links between them where the rule says one.
- **A shortcut that turns out to be no help is given up.** Starting from another table is
  quick if it leads to a few rows, and slow if it leads to most of them. So both ways take
  turns with a limited amount of work, and the first to finish gives the answer. The start
  of an order takes no turns, but it's given up after a small part of the table. The
  order of ID is given up once a page looks like taking more than a quarter of the table,
  and that can be before it reads anything. A range of IDs can end at any time, so that
  one is only given up after a sixteenth of the table was read for nothing. If a range
  covers the whole table and the page is never full, it takes about 1.25 times as long as
  the plain way.
- **Whatever is answered without the extra shortcuts is still answered with them.** The
  extras are the order of ID, routes in batches, a quick look at another table that goes on,
  and dropping rows sooner once there are enough. A request that changes something only
  takes the first. This holds for any extra that's added later. If a request runs short of
  work or memory, it starts over: without extras, then without second plans, then the plain
  way. It skips whatever it didn't use. The extras go together, so a request can lose one
  that was saving something because another cost too much. Then it's refused as usual,
  though the others alone would have been enough.
  So a read can do up to three times the work it's allowed, and a change up to four times.
  Its time limit still counts for all of it together. `turns.blood` has the details, and says
  how to add an extra.
- **An index isn't given up.** Finding the rows that point at one person costs a lookup and
  two units for each row, where looking at the whole table costs one for each. If nearly
  every row is wanted, a request can need up to about twice the limit that `check_plainly`
  needs.
- **A request never starts from a table that its login can't read.** It can name a row
  there, as in `author.id = $x`, without asking for that right. If it read the table
  anyway, the work and the time would say whether the row is there.

### Grouping and adding up

Most keys and totals are nothing but a field, as in `group by kind` or `sum(stock)`. For
those, each row is opened once and all its fields are taken out together. We call that
picking. Anything else goes the long way: each part of it opens the row and works out its
own value. `picks.blood` does the picking, and `gather` in `select.blood` chooses for
each row.

Picking only reads. So if a row has to go the long way after all, nothing has changed yet:
no work is counted, no memory is taken, and no group or total is touched. A field that's been
picked is paid for at the moment when the long way would have read it. That's why both
ways give the same answer or the same refusal, for the same work.

This is what happens to a row that's out of the ordinary:

| What's unusual | Which way it goes | Why that's safe |
| --- | --- | --- |
| A value is missing | picked | Both ways read a field with the same function, `cell_of`. |
| The row is older than the field | picked | Both take the value that the field gives to older rows. |
| A total gets too big for its type | picked | Sums are kept in 256 bits, so they can't overflow on the way. Whether the end result fits is only checked when something reads it, and that code is shared. |
| Long text that's stored outside the row's page | picked | The storage puts the whole row together before the runner sees it. |
| The text in the keys comes to more than a unit of work (1 KiB) | the long way | Picking copies the keys before they're paid for, so it only takes short ones. The long way pays first. |
| There are more than 64 keys, or more than 64 fields to pick | the keys, or the fields after those, go the long way | Finding the fields to pick isn't paid for either, so there can't be many. |
| There isn't enough memory left for the keys | the long way | That's checked before a byte is copied. The long way then refuses at its usual place. |
| The row has damage that opening it can find | the long way | The long way finds it too, and refuses. |
| A field that a key or a total wants has damage that reading it can find | the long way | The same. If only a total that has failed already wants it, neither way refuses. |
| A field has damage that reading it can't find, such as an enum choice that doesn't exist, or JSON that's cut short | picked | Neither way can tell. It still counts in `count(j)`, and it's only noticed if the value goes into the answer. |
| A field is damaged, and nothing wants it | picked | Neither way looks at it, so neither can tell. |
| The login can't read the row's table | neither | The request is refused before it runs. A reference that's used as a key is only an ID, so the row it points at isn't read. |
| Nobody has read the row's bytes yet | the long way | The long way fetches them when it needs them. |
| A total has failed already, by dividing by zero for example | that part goes the long way | Only something that's worked out can fail. A total of a plain field can't, so there's nothing to check for one that's picked. |
| A search found the row, with `matches` for example | picked | A search only says which rows are wanted. Then they're read like any others. |
| A key or a total is a score, a match or a distance | that part goes the long way | It isn't in the row, so it has to be worked out. If it's a key, all the keys go the long way. |
| The same request changed the row earlier | picked | The storage gives the row as it is now, and nothing is remembered from one statement to the next. |
| A key or a total is more than a field, such as `sum(a * b)`, `author.name` or `id` | that part goes the long way | The plain totals beside it are still picked. If one key isn't plain, all the keys go the long way. |

Two more things save time. If every key is picked, the place of each of the latest groups is
remembered, because rows of one group often come close together. It's only a guess, so the
whole key is still compared. And `min` and `max` compare short values without copying them,
whichever way the row goes.

`check_plainly` turns picking off, and `picks_tests.blood` counts how many rows went each
way.

`checks/shortcuts.py` makes up requests and compares the answers with shortcuts, without
them, and from the Python reference. `checks/plant_mistakes.py` breaks each shortcut on
purpose and makes sure that a check notices.

## A reference that can name several tables

If `owner` can be a `Person` or a `Company`, `owner.id` gives the table as well as the ID.
In an answer that's `Shown.TableAndId`, and `table` is `.None` if this login can't see that
table. Two of them are the same if both the table and the ID are. They can be grouped and
counted, but not sorted, because nothing says which table comes first.

## Point at a table before it's made

A request can name a table in a reference and only make it further on. It can add rows in
between, as long as nothing reads the new table before it's there.

```text
create table Team (name text, captain references Player optional);
insert into Team set name = 'Reds';
create table Player (name text, team references Team)
```

It means the first table that's made with that name after it. Until then, nothing else can
take the name: no other table and no enum type. If no later statement makes it, the request is refused with
`unknown_table` and nothing is changed, even if the field is gone again by then. In between, a layer is given a structure with `Player` in it, with version 0 and no
fields. It keeps its number when it's made.

## Stop a request

A request can end early in three ways, and then it changes nothing:

- It goes over a limit: work, memory, rows in the answer, or time.
- Someone sets the `stop` flag, from any thread.
- The storage gives up, for either reason.

Running code looks at the flag and the clock at least every 1,024 rows or comparisons,
and sooner when the values are long. It looks once more just before the save. A layer has
to look at both at least every 100 ms. Only the save can't be stopped once it starts.
After that, the request says what became of it.

Checking a request looks at both as well, every few milliseconds. The one thing it can't
stop is a single change to the structure of a very large database. The slowest we've
measured takes 2 to 3 seconds: dropping 1,600 tables from a database with 50,000.

A short request can finish just after its time is up, because it never got as far as
looking at the clock.

A request that's given up still has to undo what it changed, and that can't be stopped.
It's quick, except for very long text in a text index. A megabyte of Chinese or Korean
can take more than a second.

## Search text and compare vectors

- `matches` and `matches_all` use a text index to find rows when that's less work than
  reading them all. If that leaves a request short of work or memory, it starts over and
  reads them all. The answer is the same either way.
- Rows that tie on a score or a distance come back oldest first, and so do rows that tie on
  something worked out from one.
- What to look for can be 64 KiB of text at most.
- A vector can be sent as `Param.Text` or `Param.Json`, which take the type of the field
  they meet, or as `Param.Exact(.Vector(numbers))`. A long one is read once, however
  often the request names it.
- A layer without text indexes can leave out `text_entry`, `text_entries` and
  `text_range`. A request that needs them then fails, and never gets a partial answer.
  Tables on the disk are like that for now. They refuse `create text index` too, with
  `no_text_indexes`.

## Limits

**Work** is one unit for each of these:

- each row, link or index entry that's read, and each step of a walk
- each row that's sorted, changed or removed, cascades included
- every 1,024 bytes that are read as text, copied, compared or hashed, and that includes
  each comparison while sorting
- every 64 parts of an expression that are worked out
- every 64 bytes of text that are split into words, to search a row or to save one that
  has a text index
- every 64 steps through the words of a search, for each row
- every 16 numbers of a vector that are compared

Looking for rows costs at least one, even if there are none. A change to the structure
looks at the rows that are there already, and those don't count, because nobody could ask
for less of that.

**Memory** is the bytes that this request holds at once. Rows that belong to the
database don't count, and neither does anything another request holds. A delete needs
room for 16 bytes for each row that it removes or clears.

What a request looks for and compares with counts from the start, even if there are no
rows to read. A search also needs room to split the longest text that it reads. That's once for each
request, however many searches it has. For ordinary text it's about the size of the
text. It's about three times that for one long run of Chinese, Korean or Thai, and up
to 15 times for a text that's nothing but accents and other marks.

Set both to fixed numbers, never to what the server can spare just then. Otherwise a
write could be refused for good because of what someone else was doing.

**Checking** a request, before it runs, also has a limit on its work that nobody sets. It
only matters for requests that are made to be slow, such as thousands of inserts into a
table with thousands of fields, or a request that keeps changing the structure of a very
large database. They're refused with `work_limit`. A field that loses a choice is one step,
and a request can have about 400,000 of those. A field that loses a table it could point
at counts twice. The memory that checking takes isn't in the memory limit. The most we
know of is about 330 MB.

Splitting what a request looks for into words is part of checking it. About 300 different
searches of 64 KiB each are the most that one request can have, wherever the text comes
from. The memory limit does count while that happens.

## Speed

These are whole requests over the in-memory layer, in a release build, on a computer that
was busy with other work. Each time is the middle one of 15.

| Request | Time |
| --- | --- |
| One row by its ID | 4.5 µs |
| The latest ten of a customer's hundred purchases, from an index | 9.4 µs |
| Friends of friends, for someone with four friends | 23 µs |
| The sum of a million rows | 106 ms |
| A million rows, in groups | 189 ms |
| Sorting a million numbers, to get the last ten | 1.2 s |
| Sorting a million texts, to get the last ten | 1.2 s |

A row by its ID takes 1.0 µs to read the text, 2.6 µs to check it and 1.2 µs to run it.
Of the time to run it, about 0.25 µs is the in-memory layer finding the row.

To run it again:

```sh
blood bench hemolith/run
```

## Files

| File | What it has |
| --- | --- |
| `run.blood` | the calls above, in the right order |
| `services.blood` | what a layer has to do |
| `checker.blood`, `names.blood`, `expressions.blood`, `calls.blood`, `reads.blood`, `writes.blood`, `structure.blood` | checking a request |
| `searches.blood`, `searching.blood` | checking searches and distances, and running them |
| `sight.blood` | what a login can see |
| `ready.blood`, `plan.blood` | a request that has been checked |
| `choose.blood`, `lead.blood`, `explain.blood` | choosing how to read, and saying so in words |
| `runner.blood`, `loops.blood`, `turns.blood`, `select.blood`, `picks.blood`, `between.blood`, `walks.blood`, `small.blood`, `change.blood` | running it |
| `evaluate.blood`, `cell.blood`, `adder.blood`, `keeper.blood`, `seen.blood` | values, totals, sorting and repeats |
| `answer.blood`, `error.blood` | what goes in and what comes out |
| `memory.blood` and the other `memory_*.blood` | the in-memory layer |
