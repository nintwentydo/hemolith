# Formats

There are two: how a program under test talks to the runner, and how a question is written down.

## Talking to the runner

The runner starts your program once and keeps it open. It writes one JSON object per line to standard input. Your program writes one JSON object per line to standard output, in the same order, and flushes after each. Anything on standard error is shown if something goes wrong.

| Line in | Line out |
| --- | --- |
| `{"open": {"schema": "create table …", "rows": {…}}}` | `{"ok": true}` |
| `{"ask": "select …", "params": {"n": 5}}` | an answer, or an error |
| `{"dump": true}` | `{"tables": {"Shipment": [{"id": "…", "number": 1, …}]}}` |

- `open` throws away the current database and starts a new one with these tables and rows. Each row is an object with its `id`. A field that's `null` or left out is missing. Starting values don't apply.
- `ask` runs one request. It can hold several statements. The database carries over to the next line.
- `dump` gives every row of every table, with every field. The runner uses it to check that nothing else changed.
- If your program stops, the runner marks that question as failed, starts it again and carries on.
- When its input closes, your program stops by itself, with exit code 0 and nothing more to say. If it takes longer than the runner's timeout, that's a failure too.

**An answer** has the columns once, then the rows. A request that ends in a change leaves out `columns` and `rows`.

```json
{"columns": [["number", "int"], ["name", "text"]], "rows": [[1, "B"], [2, "B"]], "changed": 0}
```

**An error** needs a `code`, and `delete_blocked` needs its `blockers` too. The rest is optional, and a question only checks it if it says so. A `message` is text. Nothing checks `line`, `column` or any other key you add to an error.

```json
{"error": {"code": "delete_blocked", "message": "…", "line": 1, "column": 8,
           "blockers": [{"table": "Inspection", "field": "shipment", "count": 2}]}}
```

An error is the whole reply. Leave `error` out of an answer, instead of sending `null`. A reply to `ask` has nothing but `columns`, `rows` and `changed`. The replies to `open` and `dump` are exactly the ones above. The runner fails a question if a reply has anything else, or can't be read exactly:

- Each line is JSON in UTF-8, with no half of a character pair.
- A name is in an object once.
- A number with a point or an exponent is the shortest one that gives its float, and so is any number in a `float` field or a vector. That's what Python and JavaScript print. `0.1`, `0.10` and `1e-1` are all fine, because they're the same number. `0.10000000000000001` isn't, and neither are `1e-500` and `-0`.
- Lists and objects are nested at most 500 deep. What's inside the deepest one doesn't count.

A program that's still being built can answer with the code `not_built`. The runner counts those apart, and they still fail the run unless you pass `--allow-not-built`.

### Values

Both directions use the same forms.

| Type | In JSON | Example |
| --- | --- | --- |
| `int` | A number. Text if it's beyond 9,007,199,254,740,991 either way. | `5`, `"9223372036854775807"` |
| `decimal(2)`, `decimal` | Text | `"12.50"` |
| `float` | A number, with a point or without | `0.1`, `5` |
| `text`, `enum` | Text | `"open"` |
| `boolean` | `true` or `false` | `true` |
| `bytes` | Hex text | `"00ff"` |
| `json` | The JSON itself. A parameter that's text is always read as JSON text, so the JSON text `hi` is sent as `"\"hi\""`. | `{"a": 1}` |
| `date` | Text | `"2026-12-31"` |
| `time` | Text, with a fraction only when there is one | `"09:30:00"`, `"09:30:00.5"` |
| `timestamp` | Text in UTC | `"2026-12-31T09:30:00Z"` |
| `id` | Text, lower case | `"019b0000-0000-7000-8000-000000000001"` |
| `table_and_id` | What `owner.id` gives if `owner` can name several tables. It can be a parameter too, for any reference. A parameter like this is only JSON if it's set into a `json` field. Always an object with these two names. | `{"table": "Post", "id": "019b0000-0000-7000-8000-000000000001"}` |
| A reference, in `open` and `dump` | The row's ID. If it can name several tables, `{"table": "Post", "id": "…"}`. | |
| `vector(3)` | An array of numbers, with points or without | `[0.1, -2, 3e-05]` |
| `list(int)`, `list(int, text)` | An array, or an array of arrays | `[1, 4]`, `[[1, "a"]]` |
| A missing value | `null` | |

Floats are compared exactly, including the sign, so `-0.0` isn't `0.0`. A `float` never comes back as `-0.0`.

In a `table_and_id`, the table is `null` if this login can't see it. In a parameter, a table this login can't see is `unknown_table`, with the same words as one that isn't there. The reference has no logins, so no question covers either.

**Vectors.** The type is `vector(3)` in an answer, whatever its measure. Each number that comes back is the shortest decimal that gives its 32-bit float, as [search.md](search.md) explains. The runner compares them exactly, except that `5` and `5.0` are the same.

**A parameter that's a list** takes the type of the vector field it meets, either in `distance` or when it's saved. If it meets a JSON field, it's still JSON. The two treat long numbers differently. A vector reads each one as a float and rounds it, so `0.12345678901234567890` is fine. JSON refuses it (`bad_value`), because it would come back different. A vector can also be sent as text, such as `"[0.1, -2, 3e-5]"`. In `open` it's always a list.

A column's type is one of these names. `decimal` with no places is the result of a division. A bare `select null` has the type `null`.

### Error codes

| Code | When |
| --- | --- |
| `syntax` | The text doesn't fit the grammar |
| `too_deep` | Too many levels of nesting |
| `unsupported` | It fits the grammar, but it's left out on purpose |
| `unknown_table`, `unknown_field`, `unknown_function`, `unknown_param` | A name that isn't there. Where only a table or a small table will do, as in `exists(x)` or `list(y from x)`, it's `unknown_table`. |
| `duplicate_name` | Two tables, fields, headings or aliases with one name, or one field set twice |
| `reserved_name` | A word that can't be a name |
| `long_name` | A name with more than 63 letters |
| `type_mismatch` | Two types that don't go together, or a condition that isn't true or false |
| `bad_value` | A value that doesn't fit its type, such as a date that isn't real or a timestamp with no zone |
| `use_is_null` | `= null` and its relatives |
| `many_rows` | A small table where one value is needed |
| `no_text_index` | A search of a text field that has no text index |
| `no_words` | A search with no words in it, or a missing one |
| `too_many_words` | A search with more than 1,000 different words, or more than 65,536 bytes of text |
| `whole_row` | A row where one value is needed |
| `misplaced_total` | A total where there's nothing to add up |
| `not_fixed` | A field that varies within a group |
| `having_needs_group` | `having` with no group or total |
| `repeats` | A total that could count one row more than once |
| `distinct_total` | `sum(distinct …)` or `avg(distinct …)` |
| `count_row` | `count(customer)` without `distinct` |
| `distinct_order` | Sorting `select distinct` by something that isn't selected |
| `bad_sort` | Sorting or grouping by a constant |
| `same_both_sides` | A field compared with itself |
| `needs_where` | An update or delete with no `where` |
| `bad_count` | A `limit`, `offset` or number of steps that won't do |
| `bad_ends` | Ends that can't make a link, or a table with none |
| `end_inverse` | A way back from one end of a link that goes both ways |
| `bad_cost` | A cost field that `cheapest` can't use |
| `bad_field_option` | An option a field already has, such as a second `check`, or one it can't take |
| `bad_rule` | A rule, index, choice or starting value that can't work |
| `needs_value` | A required field with no value |
| `id_taken`, `id_fixed` | An ID that's been used, or an attempt to change one |
| `not_one` | `one` found none, or several |
| `check_failed`, `unique_clash` | A saved rule was broken |
| `missing_row` | A reference to a row that isn't there |
| `delete_blocked` | Something still points at a deleted row |
| `number_overflow`, `inexact`, `divide_by_zero` | Arithmetic that has no exact answer |
| `underflow` | A float result that isn't zero, and is too small for a float to hold |
| `work_limit` | The request needs too much work |

If your program uses other names, give the runner a JSON file that translates them with `--codes`. If one of your codes stands for several of ours, give it a list:

```json
{"no_such_table": "unknown_table", "bad_limit": ["bad_count", "syntax"]}
```

A refusal passes if the expected code is in the list. The runner then says how many refusals needed a list and which codes they were, because a long list can hide a real mistake. Keep them short.

## Writing a question

Questions live in `questions/*.txt`. Data sets live in `data/`, as `name.sql` for the tables and `name.rows` for the rows.

```text
=== Inspected shipments count once
data: shipments
why: Shipment 1 costs 500 and has two inspections. Shipment 3 costs 700. 500 + 700 = 1,200.
--- ask
select sum(cost) from Shipment where origin.name = 'A' and exists(inspections)
--- answer
{"sum(cost)": "int"}
[1200]
--- sql
select sum(cost) from shipment s join warehouse w on w.id = s.origin
where w.name = 'A' and exists (select 1 from inspection i where i.shipment = s.id)
```

Windows line ends are fine too. In a request, a schema or a parameter they stay as they're written, because text there can hold a carriage return.

The lines before the first `---`:

| Line | Means |
| --- | --- |
| `data:` | Which data set. It can also stand at the top of a file, before any question, for the whole file. |
| `why:` | How the answer was worked out. **Required.** "The evaluator printed it" doesn't count. |
| `reading:` | Names from [readings.md](readings.md) that the answer depends on |

The parts, in the order they happen:

| Part | Holds |
| --- | --- |
| `--- schema`, `--- rows` | Tables and rows for this question only, in place of `data:` |
| `--- ask` | The request, then an `answer`, `refuse` or `changed` part. A question can ask several times. |
| `--- params` | A JSON object. It goes between `ask` and its result. |
| `--- answer` | The headings and types as one JSON object, then one JSON array per row. The rows are in order. |
| `--- answer any order` | The same, but the rows can come in any order |
| `--- answer tied` | The same, with blank lines between groups of rows that tie. Order only matters between groups. Start a group with `take 2` if a limit keeps only two of its rows. |
| `--- refuse unique_clash` | The error code. Lines below it can say `mentions cost`, for a word the message must contain. `delete_blocked` needs a line such as `blocked by Inspection.shipment 2` for each field in the way. |
| `--- changed 1` | How many rows changed. **Required after any change.** On its own, with no `answer`, it means the request ended in a change. |
| `--- after` | What's different now, compared with just before the request. **Required after any change.** |
| `--- sql` | The same question for SQLite and Postgres. `--- sqlite` or `--- postgres` is for one of them. |

A row in `after` starts with `+` for a new row, `-` for one that's gone, or `~` for one that's changed. The runner compares the whole database, so anything you don't list has to be the same as before. After a refusal or a plain read, nothing may change at all, and you don't have to say so.

- **A new row** can have a label, as in `+ Warehouse F {"name": "F"}`. Then `"@F"` works in the same part and in later asks of that question. The runner finds the row by its fields and ignores its ID, unless the line gives an `id`. A field you leave out has to be missing.
- **A new table** is listed as `+ table Thing`, and its rows as usual. A new table that isn't listed is a failure, and so is one left behind after a refusal, even if it's empty.

```text
--- after
~ s1 {"cost": 800}
+ Shipment {"number": 8, "origin": "@A", "destination": "@D", "cost": 2500, "weight": null}
- s2
```

Rows have labels. In a `.rows` file a table line names the fields, and each row line has a label and a JSON array:

```text
table Warehouse name
A ["A"]
B ["B"]
table Shipment number origin destination cost weight
s1 [1, "@A", "@B", 500, null]
```

`"@A"` means the row labelled `A`. The runner turns each label into a fixed ID before it sends anything, and turns IDs back into labels in what it gets. Labels are unique across a data set. They work in `rows`, `params` and `after`, and in an answer's `id` columns, but not inside the text of a request. Text that really starts with `@` is written `@@`.

A `.rows` file can start with a line such as `schema shop`. It then uses the tables in `data/shop.sql`, so several data sets can share them. Without that line it uses the `.sql` file with its own name. Lines that start with `#` are comments, both in `.rows` files and between questions.

**Close enough.** Write `float~` for a column that holds a `score` or a `distance`, as in `{"title": "text", "score": "float~"}`. It works inside a list too, as in `list(float~)`. In `--- after`, put the `~` after the field's name: `{"rank~": 0.5}`. The program still has to say `float`, and each value has to be within `1e-12 × max(1, the larger size)` of the one written here.

Two right programs can differ in the last digits, because logarithms aren't rounded the same everywhere, and a sum can be added in another order. [search.md](search.md) works out the limit. It's off unless a question asks for it, because everything else in Hemolith has one exact answer, and being close would hide a mistake there. A score that's out by 1e-9 fails.

**Rows that tie on a score.** They come back oldest first, so their order is part of the answer. A question that depends on it names `search-ties`. Then `--shuffle` leaves its rows in the order they're written.

**Order inside a list.** If a list has an `order by` or comes from `edges` or `nodes`, its order counts. If it doesn't, write `{"any order": [1, 2]}` for the value.
