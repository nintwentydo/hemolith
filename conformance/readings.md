# Where the design is silent

The language design leaves some things open. Hemolith can't, because two implementations have to give the same answer. This page lists what the reference does in each of those places.

**These are choices made while building the tests. George hasn't decided them.** Each one is the exact and cautious reading, and most refuse something that's easy to allow later. A question that depends on one names it, so `python3 conformance/run.py --reading own-names-first` shows what changes if a choice does.

## The six you'd notice first

Someone building an app would run into these before the rest. The tables further down give each one in full.

| Name | What you'd see | The other option, and what it costs |
| --- | --- | --- |
| `exact-division` | `1 / 3` is refused, and so are most averages, because the answer never ends. | Round to a set number of places. Averages would nearly always work, but they'd no longer be exact, and someone has to choose the places. |
| `dotted-total` | `sum(shipment.cost)` is refused until you write `sum(all shipment.cost)`, even where no row can repeat. | Allow it when a unique rule proves it's safe. It's easier to write, but dropping that rule would then break queries. |
| `float-apart` | A `float` field and a `decimal` field can't meet in one sum. | Turn the decimal into a float. It's handy, but money can stop being exact without anyone noticing. |
| `errors-before-limit` | `limit 10` can fail because of a row that isn't one of the ten. | Stop early. It's quicker, but the same request can work one day and fail the next. |
| `own-id` | An ID can't be used again, even after its row is gone. | Only look at rows that still exist. Nothing has to remember deleted IDs, but an old link in an app could open a different row. |
| `two-way-ends` | On a link that goes both ways, you can't ask which row was saved as `a`. | Allow it. A filter on `a` would then miss the links saved the other way round. |

## Reading the text

| Name | What the reference does |
| --- | --- |
| `whole-request-first` | Reads the whole request, then checks every name and type in it, then runs it. A mistake in the last statement beats a failure in the first. |
| `any-one-error` | A request can break two rules at once. Any of them can be the one that's reported, but a mistake in its words, names or types beats a failure while it runs. The questions avoid it, so none depends on this. |
| `plain-names` | A name is an ASCII letter or `_`, then letters, digits or `_`. Capitals count, so `Cost` and `cost` are two names. |
| `reserved` | Nothing can be called one of these 19 words, in any mix of capitals: `select from where having and or not is null true false as distinct all between unique check constraint references`. Every other word can be a name, such as `order`, `limit`, `group` or `index`. A parameter can use all of them, because `$` comes first: `$from` is fine. The error is `reserved_name`, or `syntax` where the word could start something else, such as a unique rule. |
| `name-length` | A name has at most 63 letters. That goes for every name in a request, aliases and parameters too. The `$` in front of a parameter doesn't count. |
| `builtin-case` | Function, graph source and type names ignore case, like keywords. |
| `not-equal` | Only `!=`. `<>` is refused. |
| `no-chains` | Comparisons don't chain. `1 < x < 5` and `a = b is null` need brackets or `and`. |
| `smallest-int` | `-` before a number is part of the number, so the smallest `int` can be written. A space between them changes nothing. |
| `number-forms` | `12` is an `int`, `12.50` is a `decimal(2)` and `1e3` is a `float`. No `.5`, `5.` or zeros in front, such as `007`. |
| `literal-digits` | A decimal in a request has at most 28 digits, not counting zeros in front, and at most 28 after the point. A few values with 29 digits fit too, but only as a parameter. |
| `typed-literals` | A type can go before a quoted literal: `date '2026-12-31'`, and the same for `time`, `timestamp`, `bytes`, `json` and `uuid`, which is the ID of a row. An ID on its own can't set a reference to several tables, because it doesn't say which one. It's for places with nothing to take a type from. A plain quoted literal still works everywhere else. |
| `dot-follows` | A dot can only come after a field, a row's name or `one(…)`, with or without brackets around it. After anything else, such as `1.5`, `'x'`, `$n`, `true`, `count(…)` or a sum, it's `syntax`. After a field that isn't a reference it's `unknown_field`, and after a small table it's `many_rows`. |
| `small-table-names` | In `exists(…)`, `one(…)` and after `from` inside a function, a table or small table is a name, or names joined by dots, such as `departures` or `post.comments`. Brackets and values there are `syntax`. A graph source there, such as `exists(paths(…))`, is `unsupported`. Any other function is `unknown_function`, as it is after the main `from`, and that includes `exists(one(Warehouse where …).departures)`. `count(… where …)` takes the same names, with or without brackets, and anything else there is `syntax`, functions too. A plain `count(…)` takes any value that `count-reference` allows, so `count(one(Warehouse where …).departures)` works. **Open:** `one(…)` is a row, so its small tables could work everywhere. Allowing that later wouldn't break any request. |
| `syntax-or-unsupported` | Text that doesn't fit the grammar is `syntax`, including `in`, `like`, `join` and `select *`. `unsupported` is for things that fit the grammar and are left out on purpose. |
| `deep-nesting` | An expression can be 128 levels deep, and more is refused with `too_deep`. A field, parameter or literal is one level. Each `+ - * /`, comparison, `is null`, `not`, minus sign and function adds one to the deepest thing in it, so `1 + 1 + 1` is three. A run of `and`, or a run of `or`, adds one however long it is. Brackets, commas and dots add none, but at most 128 brackets, functions, `not`s and minus signs can be open at once. The reference also gives `too_deep` for a chain of 10,000 dots, only because Python runs out of room. No question has more than 1,000. |

## Tables

| Name | What the reference does |
| --- | --- |
| `delete-words` | `on delete restrict`, `on delete cascade` and `on delete set null`, as in SQL. `restrict` is the default. |
| `default-words` | `default` and then a literal, or `now()` on a `timestamp`. `now()` works nowhere else, and gives one moment for the whole request. |
| `type-words` | `text boolean bytes json int float date time timestamp`, `decimal(2)` and `enum('open', 'paid')`. `decimal` has to say its places, 0 to 28. |
| `table-rules` | After the fields, or between them: `unique (a, b)`, `check (a < b)`, and one `from a to b` or `between a and b`. A table can't have the same rule twice, and a unique rule can't use `id`. `unique (b, a)` is the same rule as `unique (a, b)`. Spaces, and brackets that change nothing, don't make another rule: `(a - 1) - 2 > 0` is `a - 1 - 2 > 0`. A field has at most one `check` of its own, and any others go after a comma. |
| `index-words` | `create index on Order (customer, placed)`, on its own and after its table. It can have a name before `on`, which no other index has. A table can't have the same index twice, and an index can't use `id`. It never changes an answer. |
| `choice-length` | One choice of an enum has at most 255 bytes and no control characters, which are U+0000 to U+001F and U+007F to U+009F. That rules out tabs and line breaks. |
| `later-tables` | A reference can name a table made later in the same request. Two tables that point at each other couldn't be made any other way. |
| `row-id` | Every row has a field called `id`. You can read it, compare it, sort by it and set it in an insert. Nothing can change it. Two tables can use the same ID, so comparing the IDs of rows in different tables is refused (`type_mismatch`). |
| `own-id` | An ID an app makes has to be a UUIDv7. Capitals in it don't matter, and it comes back in lower case. One that has ever been used in that table is refused, even if the row is gone. Two tables can use the same one. Setting `id` to a missing value is refused (`needs_value`), so a forgotten parameter doesn't quietly make a new ID. |
| `ends-rules` | The two ends are different, required references, and each names one table. |
| `two-way` | `between a and b inverse friends`. Both ends name the same table. `friends` gives the rows at the other end, once per link. |
| `two-way-ends` | A read or a condition can't use `a` or `b`, because it would miss the links saved the other way round. An insert or update sets them, and the table's own checks can read them. To find one link, read `first.id` from `paths(Knows, 1)`. For the same reason, `a` and `b` can't have an `inverse` each (`end_inverse`). The pair can, as in `two-way`. |
| `two-way-unique` | `unique (a, b)` treats both orders as one pair. A unique rule on only one of the two ends is refused. |
| `check-own-row` | A check reads its own row and nothing else. It can't follow a reference. |
| `several-tables` | A reference to several tables can be set, compared, grouped, counted with `distinct` and tested with `is null`. `owner.id` gives its table and ID together, and it's missing if the reference is. You can do the same things with `owner.id` as with `owner`, and also show it, count it and use `select distinct`. Two are equal if the table and the ID both are. It can't be sorted (`type_mismatch`), because nothing says which table comes first. That goes for `<`, `min` and `max` too. It can't meet an ID on its own, such as `uuid '…'`, because that doesn't say which table it's from. Any other field after the dot is `unsupported`. |
| `reference-parameter` | A parameter can be `{"table": "Post", "id": "…"}`. It can be compared with, or set into, any reference that can name that table, whether it names one table or several. It can also be compared with `owner.id`, and with the ID of a row in that table. If the reference can't name that table, it's `type_mismatch`. If there's no such table, it's `unknown_table`. A row that isn't there is equal to nothing, and setting it is `missing_row`. An ID that isn't a UUIDv7 is `bad_value`. It can't be sorted either. With nothing to compare it with, it's a `table_and_id`: `select $p` shows one, `$p is null` is false, and the table still has to be there. Two of them can't be compared with each other (`type_mismatch`), because neither says what the other has to be. Set into a JSON field, it's only JSON, whatever its table and ID say. An object with anything else in it is JSON everywhere. |

## Values

| Name | What the reference does |
| --- | --- |
| `text-takes-type` | A quoted literal or a text parameter takes the type of what it meets: a date, time, timestamp, enum, bytes, JSON, or the ID of a row. A text *field* never does. A value that doesn't fit is `bad_value`, before any row is read. |
| `text-numbers` | A text parameter can also be an `int` or a `decimal`, because that's how exact numbers travel. A quoted literal can't. |
| `float-apart` | A `float` mixes with other floats, and with number literals and parameters. Mixing a float field with an `int` or `decimal` field is refused. In a sum with a float, the numbers written beside it are floats too. A `*` or `/` part inside that sum is worked out first, by itself, so `1 / 3 * rate` works and `1 / 3 + rate` is `inexact`. |
| `float-finite` | A `float` is never infinite or "not a number". A result that's too big is `number_overflow`. One that isn't zero but would round to it is `underflow`. An exact zero is fine. `-0.0` is saved and given as `0.0`. |
| `decimal-size` | A decimal is a whole number below 2^96 with 0 to 28 places, the same as Blood's. |
| `decimal-places` | Places come from the type. `+` and `-` keep the larger number of places, `*` adds them, and `sum`, `min` and `max` keep them. `/` and `avg` give as few as needed. |
| `fits-by-value` | `1.250` fits a `decimal(2)`, because nothing is rounded. `1.255` doesn't. An `int` fits a decimal field. A decimal never fits an `int` field. |
| `exact-division` | `7 / 2` is `3.5`. `1 / 3` is refused with `inexact`. The same goes for `avg`. |
| `float-total` | A total of floats is the exact total rounded once, so the order of the rows can't change it. |
| `sum-end-only` | Only the finished total has to fit. It can pass the end of `int` on the way. |
| `json-opaque` | JSON can be saved, shown and tested with `is null`. It can't be compared, sorted or grouped (`type_mismatch`), or made unique (`bad_rule`). A JSON field can't hold a bare `null`, because it would look like a missing value. |
| `json-exact` | JSON comes back with the values it had, or it's refused (`bad_value`). So a name can't appear twice in one object, a whole number has to fit an `int`, and any other number can't change when it becomes a float. `0e99999999999999999999` is exactly 0, so it's fine. `-0.0` stays as it is. Spacing and the order of names can change. |
| `bytes-hex` | Bytes are written in hex, such as `'00ff'`, and come back in lower case. |
| `time-digits` | Times go down to a microsecond. More digits are refused. |
| `time-zone` | A timestamp has a `T` in the middle, then `Z` or how far its zone is from UTC, up to 15:59 either way. That's a sign, two digits, a colon and two digits, and `-00:00` is UTC. So `2026-12-31T09:30:00+10:00` works, and `+16:00`, `+10`, `+1000`, a small `z` or a space in place of the `T` is `bad_value`. |
| `sortable` | Text sorts by code point, `false` before `true`, and an enum in the order it was declared. `<`, `order by`, `min` and `max` all agree. |
| `enum-apart` | Two enum fields can be compared only if they declare the same choices in the same order. Otherwise it's `type_mismatch`. |

## Conditions

| Name | What the reference does |
| --- | --- |
| `extra-brackets` | Brackets that change nothing really change nothing: `(a - b) - c` is `a - b - c`, and `a and (b and c)` is `a and b and c`. The types, the levels and what can be refused are the same too. |
| `left-to-right` | `and` and `or` work from the left and stop once the answer is certain. `b != 0 and a / b > 2` never divides by zero. |
| `null-parameter` | A parameter that's missing compares as missing, so nothing matches. Only a written `= null` or `where null` is refused. |
| `same-both-sides` | `shipment = shipment` is refused. It's nearly always a missing outer name. |
| `own-names-first` | Inside a small table, its own fields beat an outer alias and a table with the same name. Adding a table later can't change what a query means. |
| `alias-names` | An alias can't match a field or way back of its own row, or an alias further out (`duplicate_name`). |
| `one-looks-first` | A `one(…)` that doesn't mention an outer row is looked up once, before its statement runs. It has to find exactly one, even if no row needed it. |

## Totals, groups and lists

| Name | What the reference does |
| --- | --- |
| `other-totals` | `min`, `max` and `avg` work like `sum`, but give a missing value for no rows. |
| `dotted-total` | `sum` and `avg` refuse anything read through a dot, even through a unique reference. `sum(all …)` allows it. It only looks for dots. A small table whose `where` finds a row twice still adds it twice. |
| `count-reference` | `count(customer)` is refused. Say `count(distinct customer)` or `count(*)`. |
| `count-table` | `count(orders where …)` counts a small table. So does `count(* from orders where …)`. `count(distinct friends)` counts each row once. `count(* where …)` is `syntax`. |
| `missing-group` | Rows with a missing key make one group. `distinct` treats missing values as the same. |
| `group-expression` | You can group by an expression, then select that same expression, or a longer one that starts with it. It has to have the same parts in the same order. Spacing, brackets that change nothing and the names of inner aliases don't matter. A parameter is only the same as itself, whatever it holds. `a and b` can start a longer run of `and` in the same way, and so can `a or b`. |
| `having-needs-group` | `having` needs a group or a total. |
| `having-first` | Groups that `having` drops never have their columns worked out. |
| `errors-before-limit` | A row or group that isn't wanted can still fail the request, even with `limit 0`. `offset` and `limit` only apply once everything is worked out: `where` for every row, `having` for every group, and the columns and every sort key of all they keep, even if that's one row or an earlier key has settled the order. Repeats go before them too. The same goes for `list`, and `exists` doesn't stop at the first row it finds. |
| `output-name-wins` | In `order by`, a heading beats a field with the same name, even inside a longer expression. Before a dot, inside a total and inside a small table, a name never means a heading. A heading can't be used anywhere but `order by`. |
| `no-positions` | `order by 1` and `group by 1` are refused. |
| `limit-forms` | `limit`, `offset` and the steps in `paths` take a whole number or a parameter, not a sum. |
| `list-only-tail` | Only `list` takes `order by`, `limit` and `offset`. `one`, `exists`, `count` and the other totals don't. |
| `list-distinct` | `list(distinct …)` works like `select distinct`. |
| `lists-in-lists` | Lists can go 32 deep, one inside another. One more is `too_deep` before anything runs, even if there are no rows to put in it. |
| `list-opaque` | A list can't be compared, sorted, grouped or used with `distinct`. |

## Graph sources

| Name | What the reference does |
| --- | --- |
| `cost-rule` | `cheapest` needs a required `int` field with a check that keeps it at zero or more, such as `check (cost >= 0)`, `check (0 <= cost)` or `check (cost > -1)`. That can be seen before reading any rows. |
| `cost-overflow` | Only the least total has to fit an `int`. A dearer route that doesn't fit changes nothing. The reference refuses even if `where` would drop that pair, or `limit` would cut it. A program that never looks at the pair can answer, whichever of the two is the reason, and no question tests that. It can only stop early if nothing in the request could fail on a route it hasn't reached, because `errors-before-limit` covers those. |
| `steps-from-one` | `paths(Shipment, 0)` is refused. |
| `two-way-loop` | A two-way link from a row to itself is one step, not two. |

## Changes

| Name | What the reference does |
| --- | --- |
| `row-rules-now` | Types, required fields and checks apply as each statement runs. Unique rules and references are looked at once, at the end of the request. |
| `cascade-now` | `cascade` and `set null` happen with the delete, so the next statement sees them. |
| `row-gone` | Until the request ends, a reference can point at a row that an earlier statement deleted, or that a later one will add. It can still be compared, changed and tested with `is null`. Reading anything through it is `missing_row`, its `id` and its ways back included. A link with an end that isn't there is left out of `paths`, `reachable`, `shortest` and `cheapest`, and out of a way back that goes both ways, such as `friends`. It's still a row of its own table. |
| `blocked-at-end` | A delete is refused if a row that still exists at the end of the request points at something it removed. |
| `count-changed` | `changed` counts the rows each statement matched or added. It leaves out rows that went because of a delete rule. |
| `set-by-id` | A reference can be set to a row's ID. That's how two rows that need each other can be added together. If the ID's table is known, the reference has to allow that table. |

## Headings

| Name | What the reference does |
| --- | --- |
| `heading-text` | Without `as`, a column that's only a field, or only a dotted name such as `origin.name`, uses its last name. So does a dotted name after a function: `one(T).n` becomes `n`. Anything else uses its text exactly as written, however long it is. Brackets are part of the text, so `(n)` stays `(n)`. |

## Search

[search.md](search.md) has each of these in full.

| Name | What the reference does |
| --- | --- |
| `search-words` | A word is letters and digits. Case and accents don't matter. `SKU-1042` is found by `sku`, `1042` and `sku1042`. Scripts without spaces, and Korean, go by single letters and pairs. |
| `search-any-word` | `matches` finds rows with any of the words, and `matches_all` finds rows with all of them. |
| `search-index-first` | Searching a field needs a text index on it. Without one it's `no_text_index`, and never a slow search. |
| `search-needs-words` | A search with no words in it is refused (`no_words`), and so is a missing parameter. It isn't an empty answer. |
| `search-fixed` | What to look for is quoted text or a parameter. It can't come from a field, so one search can't look for something different in each row. |
| `search-word-limit` | A search has at most 1,000 different words and 65,536 bytes of text (`too_many_words`). |
| `score-whole-table` | `score` counts words across the whole table, whatever the request filters out. It sees changes that earlier statements in the request made. |
| `score-missing` | `score` is 0 for a text that doesn't match, and missing for a missing text. |
| `search-ties` | Rows that tie on `score` or `distance` come back oldest first. |
| `vector-rounding` | A vector's numbers are kept as 32-bit floats, and come back as the shortest decimal that gives the same one. `0.1` comes back as `0.1`. A number with more digits than that comes back shorter. |
| `vector-refused` | `bad_value` for the wrong length, a number that's too big, or all zeros with cosine. A missing vector to compare with is `bad_value` too. |
| `vector-opaque` | A vector can't be compared, sorted, grouped, made unique or given a starting value. |
| `vector-measure` | The field says how `distance` measures, and cosine is the default. |

## Left out

The design mentions these but gives no spelling or rule, so there are no questions about them yet: changing a table after it's made, showing the first few rows that block a delete, naming the field a row goes by, previewing a delete, filtering links before a search, and joining tables that have no reference.
