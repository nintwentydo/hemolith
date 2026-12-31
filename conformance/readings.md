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
| `later-tables` | A reference can name a table made later in the same request. Two tables that point at each other couldn't be made any other way. If the table never comes, it's `unknown_table`, unless the reference or its own table has gone again by then. Renaming a table to that name counts too. But a reference can't end up with the same table twice, so then it's `duplicate_name`. |
| `row-id` | Every row has a field called `id`. You can read it, compare it, sort by it and set it in an insert. Nothing can change it. Two tables can use the same ID, so comparing the IDs of rows in different tables is refused (`type_mismatch`). |
| `own-id` | An ID an app makes has to be a UUIDv7. Capitals in it don't matter, and it comes back in lower case. One that has ever been used in that table is refused, even if the row is gone. Two tables can use the same one. Setting `id` to a missing value is refused (`needs_value`), so a forgotten parameter doesn't quietly make a new ID. |
| `ends-rules` | The two ends are different, required references, and each names one table. |
| `two-way` | `between a and b inverse friends`. Both ends name the same table. `friends` gives the rows at the other end, once per link. |
| `two-way-ends` | A read or a condition can't use `a` or `b`, because it would miss the links saved the other way round. An insert or update sets them, and the table's own checks can read them. To find one link, read `first.id` from `paths(Knows, 1)`. For the same reason, `a` and `b` can't have an `inverse` each (`end_inverse`). The pair can, as in `two-way`. |
| `two-way-unique` | `unique (a, b)` treats both orders as one pair. A unique rule on only one of the two ends is refused. |
| `check-own-row` | A check reads its own row and nothing else. It can't follow a reference. |
| `several-tables` | A reference to several tables can be set, compared, grouped, counted with `distinct` and tested with `is null`. `owner.id` gives its table and ID together, and it's missing if the reference is. You can do the same things with `owner.id` as with `owner`, and also show it, count it and use `select distinct`. Two are equal if the table and the ID both are. It can't be sorted (`type_mismatch`), because nothing says which table comes first. That goes for `<`, `min` and `max` too. It can't meet an ID on its own, such as `uuid '…'`, because that doesn't say which table it's from. Any other field after the dot is `unsupported`. |
| `reference-parameter` | A parameter can be `{"table": "Post", "id": "…"}`. It can be compared with, or set into, any reference that can name that table, whether it names one table or several. It can also be compared with `owner.id`, and with the ID of a row in that table. If the reference can't name that table, it's `type_mismatch`. If there's no such table, it's `unknown_table`. A row that isn't there is equal to nothing, and setting it is `missing_row`. An ID that isn't a UUIDv7 is `bad_value`. It can't be sorted either. In a JSON field it's only JSON, and so is an object with anything else in it. |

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
| `errors-before-limit` | A row that `limit` would cut can still fail the request, because columns are worked out first. |
| `output-name-wins` | In `order by`, a heading beats a field with the same name, even inside a longer expression. Before a dot, inside a total and inside a small table, a name never means a heading. A heading can't be used anywhere but `order by`. |
| `no-positions` | `order by 1` and `group by 1` are refused. |
| `limit-forms` | `limit`, `offset` and the steps in `paths` take a whole number or a parameter, not a sum. |
| `list-only-tail` | Only `list` takes `order by`, `limit` and `offset`. `one`, `exists`, `count` and the other totals don't. |
| `list-distinct` | `list(distinct …)` works like `select distinct`. |
| `list-opaque` | A list can't be compared, sorted, grouped or used with `distinct`. |

## Graph sources

| Name | What the reference does |
| --- | --- |
| `cost-rule` | `cheapest` needs a required `int` field with a check that keeps it at zero or more, such as `check (cost >= 0)`, `check (0 <= cost)` or `check (cost > -1)`. That can be seen before reading any rows. |
| `cost-overflow` | Only the least total has to fit an `int`. A dearer route that doesn't fit changes nothing. The reference refuses even if `where` would drop that pair. A program that never looks at the pair can answer, and no question tests that. |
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

## Changing the structure

George decided four things here. A request happens completely or not at all. Making a field required, or adding a unique or check rule, looks at the saved rows first. Anything that loses data waits for `with data`. No value changes without anyone being told. The rest are choices.

| Name | What the reference does | The other option, and what it costs |
| --- | --- | --- |
| `convert-types` | These types convert: `int` to `decimal` or `float`, `decimal` to `decimal` or `int`, an enum to an enum, and a reference to a reference. Each value has to fit exactly. Every other pair of two types is `cannot_convert`, even in an empty table. | Convert more pairs, such as `int` to `text`. It's handy, but someone has to choose how each value is written, and turning it back can fail. |
| `same-type` | Any type can become itself, such as `int` to `int`, and nothing changes. A field that goes from its own choices to an enum type with the same ones does change type. Postgres allows it too. | Refuse it. That would catch a slip in a script, but the script couldn't run twice. |
| `converted-default` | A default becomes the new type the way a row's value does. If it doesn't fit, that's `does_not_fit`. If it's a choice that the new ones leave out, it's `choice_in_use`, the same as for `drop value`. That's asked before any row is looked at. | Drop the default. The change would work, but new rows would be refused or missing a value later on. |
| `check-after-type` | When a field changes type, its table's checks are read again once the list ends. One that makes no sense by then refuses the list, with the code that check would get in `create table`. If it uses a choice that would be gone, it's `choice_in_check` (see `words-in-checks`). The rows are only asked about the checks that use the field, and only if the field has to be written again in every row (see `one-rewrite`). | Ask every check on the table. That would never find anything more, because the other values stay as they are. But Hemolith would read every row for nothing, and a refusal could be about this table when another one's check was written first. Or drop the check. That loses a rule without anyone being told. |
| `structure-in-turn` | Some things are asked in turn, as each change comes. It has to find what it names, its new name can't be in use, it can't take away something that a rule uses, and it has to be able to turn the type over. So a field can't be dropped or renamed before the check that uses it, and it can't take the name of a way back. A table has room for one pair of ends and one `named by`, so a second one is refused then too. Whether the structure is allowed as a whole waits until the list ends. That covers the ends of a link (`bad_ends`, `one_end_unique`, `end_inverse`), `on delete set null` on a field that isn't optional, a rule or an index that's there twice, a rule that uses a JSON field or the same field twice, a way back with a name that something else has, and a reference that names a table twice. It also covers the rows, what the checks say, and what `structure-list` and `last-one` say. So `alter column x set optional, alter column x drop optional` works on an end of a link, and two whole numbers that a check compares can both become floats. That goes for `create table` too. | Ask everything after each change. It'd catch a slip that a later change hides, but related changes could only come in one order. Or ask everything once, when the list ends. The order wouldn't matter at all, but Hemolith would have to guess what a name meant in between. |
| `structure-list` | Structure commands next to each other make one list, `create table` included. Anything that reads or changes rows ends it, and the rows have to suit the structure it leaves. So `add unique (a), drop unique (a)` works even if two rows clash, because nobody could ever have seen that rule. A table or an enum type can also be dropped before the fields that use it. By the end of the list, each of those fields has to be gone or have another type, or it's `table_in_use` or `type_in_use`. A new table or type with the same name doesn't count, because it's a different one. The links that a dropped table takes away are its fault, so they don't fit if their field stays (see `blamed-change`). | Make the rows suit each change before the next one runs. A list would then mean the same as its changes sent one by one, but it could be refused over something nobody could ever have seen, and Hemolith would have to go through the rows for every change. Or only let a table go first if every table that uses it goes too. There'd be less to keep track of, but the order would matter for fields and not for tables. Or count the whole request as one list. It's simpler to explain, but a request couldn't convert a field, tidy its rows and convert it again. |
| `one-rewrite` | Once a change in a list means that a field has to be written again in every row, any later change of its type in that list is `converted_twice`, even to the type it has by then or to one it could never become. The same goes for a field the list added. Three changes don't need that: to the type it already has, from a reference to several tables to another list of several, and to a field's own choices if at least one stays, the ones that stay keep their order, and the new ones come last. An enum type with a name doesn't count, and neither do `add value` and its relatives. | Allow one change of type for each field in a list, whatever it is. It's easier to explain, but it'd refuse lists that lose nothing and cost nothing. Or let a field keep its rows when none of its choices stay. Hemolith would have to read every row anyway, to see that none of them has an old choice, and there'd be one more case to explain. |
| `new-field-rows` | A new field's default goes into the rows that are there, whether or not the field is optional. `now()` is the request's one moment. If the same list then sets or drops the default, that's only for new rows. So `add column c int default 5, alter column c drop default` fills the old rows and leaves no default. | Leave an optional field missing in old rows. Then the same declaration gives old and new rows different values. Or use the default the list ends with. There'd be no way to fill the old rows without keeping a default, except in two requests. |
| `drop-rules-first` | A field can't be dropped while a check, unique rule, index, the ends or `named by` uses it, even one written beside the field. Its default, delete rule and way back go with it. | Drop the rules too. It's less typing, but a rule on two fields could vanish because one of them went. |
| `rename-follows` | A new name reaches everything that uses it: references, ways back, unique rules, indexes, ends, `named by`, defaults and saved rows. A name inside a check is the exception, so that's refused. A table, a field, an enum type or a choice can be renamed to the name it has, and nothing changes. | Rewrite the check. It's possible, but the saved words of a rule would change without anyone writing them. For its own name, Postgres refuses it. That would catch a slip in a script, but the script couldn't run twice. |
| `last-one` | Once a list ends, every table needs a field, and every enum needs a choice, whether it's a type with a name or a field's own list. If one has none left, it's `bad_rule`. Until then it can go without, because nobody can ever see it (see `structure-list`). So `drop column size with data, add column b int optional` works, and so does `alter type S drop value 'a'; drop type S`. | Ask after each change. It's simpler to explain, but someone who replaces a table's only field has to think about the order. Or allow a table with no fields. Its rows would hold nothing but an ID, and `create table` can't make one. |
| `id-stays` | The field `id` can't be changed, renamed or dropped (`id_fixed`). | None that keeps references working. |
| `dropped-table-ids` | A new table with a dropped table's name is a different table, so its IDs can be used again. | Remember the IDs of dropped tables. An old link could never reach a new row, but the list would never shrink. |
| `both-ways-later` | Adding `between a and b` asks every unique rule on the pair again, because two rows can be the same pair in opposite orders. If a rule names one end only once the list ends, it's `one_end_unique`, or `bad_rule` in a table that the list made. | Leave the rows as they are. The table would then break a rule it says it has. |
| `one-reference-end` | Once a list ends, each end of a link has to be a required reference to one table, and the ends of a pair have to point at the same one (see `ends-rules`). Otherwise it's `bad_ends`. To change that for good, drop the ends. | Drop the ends too. Queries that follow the link would stop working. |
| `enum-types` | `create type Status as enum ('open', 'shut')` names a list of choices. A field uses it by name, and a change to the type reaches every field that does. It can't share a name with a built-in type (`reserved_name`). It can't be dropped if a field still uses it once the list ends (see `structure-list`). If the field gets its own choices instead, its rows keep the ones that are still there. | Copy the choices into each field. The fields could then drift apart. |
| `words-in-checks` | A check uses a field if that word is in it, and a choice if that quoted text is in it. So `check (d > date '2020-01-01')` uses a field called `date`, and `check (t = 'a')` uses the choice 'a' of every field in its table. A field or a choice that a check uses can't be dropped or renamed (`field_in_use`, `choice_in_check`), and a new type for the field asks the check again (see `check-after-type`). | Work out what each word means. It'd refuse less, but the part of Hemolith that keeps the structure would have to read expressions. This way it sometimes refuses a change that would be fine, and never the other way round. |
| `shared-names` | Tables and enum types share their names. A second one with the same name is `duplicate_name`, whichever came first, for making one and for a new name. A name is free again as soon as its table or type has gone, even inside a list. | Let a table and a type have the same name. There'd be one rule less, but the same word would mean two things, and Postgres couldn't take the tables over: a table there is a type as well. |
| `own-choices` | `alter column c add value` and its relatives only work on a field that lists its own choices. For a field that uses an enum type, change the type (`bad_field_option`). | Change the type through the field. A change to one table would then reach others without saying so. |
| `new-choice-last` | A new choice goes at the end, so it sorts last. A renamed one keeps its place. | Say where it goes, as Postgres can. It's more to build, and changing to a new list of choices already does it. |
| `rule-names` | `add constraint n` gives a rule a name, which only has to be different within its table. A rule can also be dropped by what it says, whether or not it has a name, and `unique (b, a)` finds `unique (a, b)`. If a list has two that say the same, the one made first goes. In the same way, `drop between b and a` finds `between a and b`. | Names for the whole database. Error messages could be shorter, but common names would run out. |
| `drop-nothing` | Dropping a rule, index, type or choice that isn't there is refused. `drop default`, `drop optional`, `drop inverse` and `set optional` work even if there's nothing to do, as in Postgres. | Refuse those too. It would catch more slips, but a script couldn't make sure of something without looking first. |
| `named-by-words` | `add named by f` says which field a row goes by, and so does `named by f` inside `create table`. Any field will do. `id` is `bad_rule`. A table has one at most, so adding another is `bad_rule`, and so is dropping one the table isn't named by. It changes no answers here. | Allow several. Messages would be longer. |
| `index-order` | `create index on T (a, b desc)`. An index with another order is another index. It never changes an answer. | Treat `(a)` and `(a desc)` as one, because an index can be read backwards. It saves space, but it's harder to explain for two fields. |
| `clear-no-first` | If a new check is clearly false for some saved rows and can't be worked out for others, it's `check_failed` and lists only the clear ones. If it isn't clearly false for any, the code is the one that the row with the lowest ID gives, such as `divide_by_zero`. | Stop at the first row that goes wrong either way. It reads fewer rows, but the reason would depend on which row came first. |
| `first-problem` | If saved rows don't suit a list for several reasons, the refusal is about one. First, losing data without `with data`: the earliest change. If a table goes, that covers whatever the list took from it before, so `alter table T drop column x; drop table T with data` works. Then a new field with nothing to put in its rows: the earliest change that made one required. Then a value that doesn't fit: the table made first, then the earliest change to blame, then the field made first. Then a key that's too long for an index (`key_too_long`), but only in a database on disk. The reference has no such limit, and neither does Hemolith in memory, so no question covers it. Then a clash: the unique rule made first. Then a check: the first table in the request with a rule that still has to be asked, then its checks in the order they were made. A rule that a later change drops again doesn't count. | Always take the earliest change. It's simpler to explain, but Hemolith would have to finish every row for one change before it could look at the next, or list only some of the rows. |
| `built-again` | A unique rule that has to be built again counts as made at that moment, and it's asked again when the list ends. That goes for a rule on a field that has to be written again in every row (see `one-rewrite`), and for one on both ends when a link starts or stops going both ways. Any other new type leaves every value as it is, so it leaves the rule alone too. Two rows that clash by then can still be put right later in the request. | Build the rule again for every new type. It's easier to explain, but Hemolith would read every row for nothing, and refuse a request that ends with nothing wrong. Or leave the rule alone when a link stops going both ways, because two pairs that differed still do. It'd save some reading, but what the rule holds is saved in another way from then on. Or keep the place the rule had. Hemolith would then have to remember when each rule was first made, only to choose between two refusals. |
| `names-at-the-end` | A refusal about saved rows uses the names the whole list leaves. After `alter column c drop optional, rename to Thing`, it's about Thing. | Use the name from the change that caused it. It would match that part of the request, but the rows are judged once the new names are in place, so Hemolith would have to keep both. |
| `blamed-change` | When a value doesn't fit, this is the change to blame for `first-problem`. It's the one that took the value's place away: the choice, or the table it points at. A change of type is only to blame for the values that it can't turn over itself. So after `drop value 'a', alter column s type enum('c')`, 'a' is the first change's fault and 'b' is the second's. If a table comes back and goes again, the last time counts. For a missing value, it's the last change that made the field required. Rows that one change spoils in one field are counted together, so two choices that two changes drop are two problems. | Blame a change of type that writes the field again for all of its rows. There'd be one number for the field, but it would count rows that an earlier change had already spoiled. Or blame the first change that touched the field. There's less to remember, but a refusal could be about a change that spoiled nothing, such as a new name for a choice. |
| `table-back` | A reference that loses a table and gets it back in the same list keeps its rows, under the table's new name if it has one. The list ends with that table allowed, so nothing is wrong. If it's lost again, the last loss is to blame. A table that's dropped doesn't come back, even if a new one has its name. | Treat it like a choice. It'd be one rule for both, but it would refuse a list that leaves every row fine. |
| `dropped-choice` | A choice that's dropped is gone, even if the same list adds one with the same name. So the rows that had it don't fit. It's the same as for a field: dropping one and adding another with its name doesn't bring the old values back. | Let the rows keep it if the list ends with that choice on it. Someone could then drop a choice and add it again to move it to the end of the order. Now they have to leave it where it is, or move the rows to another choice first. |

## Left out

The design mentions these but gives no spelling or rule, so there are no questions about them yet: showing the first few rows that block a delete, previewing a delete, filtering links before a search, and joining tables that have no reference.
