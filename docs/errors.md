# Error codes

Every error has `settled` and `maybe_done`, which say [what became of your change](changes.md#what-an-error-tells-you). The code says why. The message is for people, and its wording can change.

A program needs six rules for most of this page. **Keep them in this order:**

1. If the answer doesn't [have your request's name](http.md#naming-a-request), it says nothing about your request, whatever its code and marks are. Take it as "nobody knows". If the request only reads, ask again. If it's a change that had a `write_id`, send the same request again with the same one. **If it had none, don't send it again before you've [looked at the data](changes.md#when-you-cant-ask).** Changes to users, roles and databases never have one, and [have rules of their own](users.md#if-you-dont-hear-back).
2. If the code is `saved_without_answer`, `write_id_reused`, `write_id_too_old` or `damaged_reply`, do [what's said about it](changes.md#what-an-error-tells-you). The marks aren't enough for those four.
3. If `maybe_done` is `true`, the change may have happened. Send it again with the same `write_id` to find out. Without one, [look at the data](changes.md#when-you-cant-ask).
4. If the code is one of the [busy ones](#busy), wait a second and send the same thing again, with the same `write_id`.
5. If the code is [about your data](#about-your-data), tell the person who's using your app, or change what you send. **Read [when to use a new ID](changes.md#what-an-error-tells-you) first.**
6. Anything else is a mistake to fix in the app, or a job for whoever runs the server.

Many errors have a `position`, which says where in the query they are, and some have a `correction` in `details`.

## About your data

A right query can get these, depending on what's saved. An app should expect them.

| Code | What happened | What to do |
| --- | --- | --- |
| `unique_clash` | Another row already has that value. | Use the row that's there, or choose another value. |
| `check_failed` | A row would break a check. | Change the value. The message shows the check. |
| `needs_value` | A required field has no value. | Send one. |
| `bad_value` | A value doesn't fit its field, such as a date that doesn't exist or a decimal with too many places. Or the whole row is too big. | Fix the value. Hemolith doesn't round. If it's the row, see [limits](http.md#limits), and split it over two tables. |
| `not_one` | `one` found no row, or more than one. | Often this means "it's gone" or "somebody got there first". |
| `missing_row` | A reference points at a row that isn't there. | Check the ID. |
| `delete_blocked` | Other rows still point at what would go. In `details`, `blockers` has the table and field they're in, how many there are, and the IDs of a few in `first`. `hidden_blockers` is `true` if there are more in tables that this login can't read. | Delete or change those first. |
| `id_taken` | This table has already used that ID. | Make a new one. |
| `does_not_fit` | Rows that are saved are in the way of a change to the structure. Or a delete would clear a reference in another row, and that row would then be too big to save. That can happen to a row that was nearly too big before its table got another field. | Fix those rows first. The message says which ones, if this login can read them. For a change to the structure, [they're in `details` too](structure.md#changes-that-go-through-every-row). |
| `key_too_long` | A value is too long for an index or a unique rule. | Shorten it. |
| `number_overflow` | The result of a sum is too big. | Change the sum, or use smaller numbers. |
| `underflow` | The result, or a value you sent, is too small for a `float` to hold, and isn't zero. | Change the sum or the value. |
| `inexact` | The exact result never ends, or has too many digits. `1 / 3` is one. A value you sent can have too many as well. | Do the division in your app, or send fewer digits. |
| `divide_by_zero` | It divides by zero. | Leave those rows out with `where`. |
| `structure_changed` | The structure kept changing while the request was starting. | Send the same thing again. |

## Mistakes in a query

The same query is refused every time, so fix the query.

### Names

| Code | What happened | What to do |
| --- | --- | --- |
| `unknown_table`, `unknown_field`, `unknown_type` | There's nothing by that name, or this login has no permission for it. | Check the spelling, capitals too. |
| `unknown_param` | The query has a `$name` that wasn't sent. | Add it to `parameters`. |
| `unknown_function`, `unknown_source` | There's no such function. | See [totals](queries.md#totals), [related rows](queries.md#related-rows) and [routes](queries.md#routes). |
| `duplicate_heading` | Two columns of the answer have the same name. | Give one another name with `as`. |
| `duplicate_name` | Something is named or set twice. | Take one out, or give it another name. |
| `reserved_word`, `bad_name` | That can't be a name. | Choose another. See [the reserved words](tables.md#a-table). |

### Rows and values

| Code | What happened | What to do |
| --- | --- | --- |
| `many_rows` | A dot follows many rows, or many rows are used as one value. | Use `count`, `exists`, `sum` or `list`. |
| `whole_row` | A whole row is used as a value. | Pick a field, such as `origin.name`. |
| `type_mismatch` | Two values of different types meet, or a condition isn't true or false. | Compare like with like. |
| `null_comparison` | `= null` or `!= null` | Use `is null` or `is not null`. |
| `same_both_sides` | A field is compared with itself. | Name the outer row with `as`, and say which one you mean. |
| `missing_where` | An `update` or `delete` has no `where`. | Add one, or `where true` for every row. |
| `id_fixed` | It tries to change a row's ID. | Add a new row. |
| `not_supported`, `unsupported` | Hemolith doesn't do that, or not yet. | The message says what to use. |
| `no_text_index`, `no_text_indexes`, `not_text` | It searches in text, or makes an index for that. A server [can't do that yet](differences.md#not-there-yet). | Use something else beside it. |

### Totals, groups and order

| Code | What happened | What to do |
| --- | --- | --- |
| `repeats` | A total could add the same row more than once. | [Start from that row's table](queries.md#adding-up-the-right-thing). |
| `misplaced_total` | A total is where there's nothing to add up, such as in `where`. | Use `having`. |
| `not_fixed` | A field differs within a group. | Put it in `group by`, or use a total. |
| `having_needs_group` | There's a `having` with no group or total. | Use `where`. |
| `count_row` | `count(origin)` | Use `count(distinct origin)` or `count(*)`. |
| `distinct_total` | `sum(distinct …)` or `avg(distinct …)` | Start from the right table. |
| `distinct_order` | It sorts by something that `select distinct` has dropped. | Select that too. |
| `bad_sort` | It sorts or groups by something that's the same for every row. | Use a field or a heading. |
| `misplaced_order` | `order by` is in a function that has no order. | Only `list` takes it. |
| `bad_limit`, `bad_count` | `limit`, `offset` or a number of steps isn't a whole number that will do. | Use a plain number or a parameter. |
| `bad_cost` | `cheapest` can't use that field. | It has to be a required `int` with a check such as `cost >= 0`. |
| `bad_ends` | The table isn't a link, or its ends don't fit. | See [a table as a link](tables.md#a-table-as-a-link). |

### Spelling and punctuation

These have a `position`, unless a parameter is to blame. Then `details` has its name, as `parameter`.

| Code | What happened |
| --- | --- |
| `expected` | Something else should be here. The message says what. |
| `misspelt_keyword` | A keyword is nearly right. |
| `clause_order` | The clauses are in the wrong order, or one is there twice. |
| `implicit_alias` | A new name has no `as` in front of it. |
| `select_star` | `select *`. Name the fields. |
| `wrong_quotes` | Double quotes. Text goes in single quotes, and names in none. |
| `unclosed_text`, `unclosed_bracket`, `extra_bracket` | A quote or a bracket has no partner. |
| `trailing_comma`, `unexpected_character`, `bad_operator` | Something is there that doesn't belong. |
| `comparison_chain`, `not_needs_brackets` | `1 < x < 5`, or a `not` that needs brackets |
| `dot_not_allowed` | A dot is where it can't be. |
| `bad_function_use` | A function has the wrong thing in its brackets. |
| `bad_parameter` | A `$` has no name after it, or stands where a name should be. |
| `bad_number`, `number_out_of_range` | A number is written wrongly, or is too big. |
| `bad_date`, `bad_time`, `bad_timestamp`, `bad_uuid`, `bad_bytes` | A value like `date '…'` isn't written the way it has to be. |
| `empty_request`, `empty_statement` | There's nothing there. |
| `too_long`, `too_deep` | The text is too long, its brackets go too deep, or there are more than 32 lists inside each other. |

## Mistakes in the structure

| Code | What happened | What to do |
| --- | --- | --- |
| `table_taken`, `field_taken`, `inverse_taken`, `rule_taken`, `index_taken`, `choice_taken` | There's one with that name already. | Choose another name. |
| `unknown_choice`, `unknown_rule`, `unknown_index` | There's nothing like that to change. | Check how it was made. |
| `loses_data` | It would throw data away. | Add `with data` if that's what you want. |
| `not_empty` | The rows that are there would have nothing in the new field. | Make it `optional`, or give it a `default`. |
| `table_in_use`, `field_in_use`, `type_in_use`, `choice_in_use`, `choice_in_check` | Something else in the structure still uses it. | Change that first, in the same request if you like. |
| `not_structure` | `/structure` only takes structure commands. | Send it to `/query`. |
| `no_fields`, `undeclared_field`, `field_twice` | A table has no fields, or a rule names a field that isn't there, or names one twice. | Fix the list of fields. |
| `bad_field_option`, `bad_decimal_places`, `bad_length`, `bad_vector` | An option or a size doesn't suit the field. | See [field types](tables.md#field-types). |
| `bad_default`, `default_not_allowed`, `now_needs_timestamp` | The default doesn't suit the field. | Change the default or the type. |
| `no_choices`, `bad_choice`, `choices_are_shared` | The list of choices won't do, or belongs to a type that other fields use. | Change the list, or use `alter type`. |
| `bad_rule`, `bad_check`, `not_comparable`, `rule_twice`, `index_twice` | The rule or index can't work, or is there already. | See [rules](tables.md#rules). |
| `same_ends`, `end_not_reference`, `end_several_tables`, `end_optional`, `ends_differ`, `one_end_unique`, `end_inverse`, `not_both_ways` | The two ends can't make that kind of link. | See [a table as a link](tables.md#a-table-as-a-link). |
| `null_needs_optional` | `on delete set null` is on a field that isn't optional. | Make it `optional`, or choose [another rule](tables.md#what-happens-on-a-delete). |
| `not_reference` | That only works on a reference. | See [references](tables.md#references). |
| `cannot_convert` | The values can't become the new type. | Add a new field, and copy them across. |
| `converted_twice` | The field is new in this request, or its type has changed in it already. | Give it the right type the first time. |
| `numbers_ran_out`, `slots_ran_out` | The table or the database has had as many fields or tables as it can. The ones you've dropped count too, and a change of type can use one up. | Make a new one. |

## The request itself

| Code | What happened | What to do |
| --- | --- | --- |
| `bad_json`, `bad_utf8` | The body isn't valid JSON. | Use a JSON library to write it. |
| `json_too_deep` | It has too many lists or objects inside each other. | The message says how many it can have. |
| `missing_request_field`, `unknown_request_field`, `repeated_request_field`, `bad_request_field` | A field of the request is missing, unknown, there twice or of the wrong type. | See [a request](http.md#a-request). |
| `bad_parameter`, `bad_parameter_name`, `repeated_parameter`, `too_many_parameters` | A parameter isn't written the right way. | See [values](http.md#values). |
| `wrong_type`, `bad_text`, `overflow`, `out_of_range`, `no_time_zone` | A parameter's value doesn't fit its type. | Fix the value. |
| `json_name_twice` | An object in a `json` value has the same name twice. | Take one out. |
| `json_int_too_big`, `json_too_many_digits` | A number in a `json` value is too big, too close to zero, or has too many digits to keep. | Put it in quotes. |
| `not_read_only` | `read_only` was `true`, and the query changes something. | If it should only read, fix the query. If you do want the change, leave out `read_only`, and use a new `write_id` if you sent one. |
| `bad_write_id` | The `write_id` isn't a UUIDv7. | Make one with a library. |
| `write_id_too_new` | Its time is more than a day ahead. | Check the clock. |
| `write_id_too_old` | It's so old that the server can't tell whether it came before. It can also get that old while the change is running. **Nobody knows whether the change happened.** | [Look first](changes.md#when-you-cant-ask). |
| `write_id_reused` | The same ID came with something else before. **That write may have happened.** | Send that one again, exactly as it was. If you don't have it any more, [look first](changes.md#when-you-cant-ask). Use a new ID for each change. |
| `time_limit_too_long` | It asks for more time than the server allows. | Ask for less. |
| `wrong_content_type`, `compressed_body`, `body_too_big` | The body isn't plain JSON, or is too big. | See [limits](http.md#limits). |
| `unknown_path`, `wrong_method`, `bad_target` | There's no such address, or it takes another method. | See [addresses](http.md#addresses). |
| `bad_http`, `http_version`, `bad_chunks`, `bad_expectation`, `repeated_header`, `bad_request_id`, `head_too_big` | Something is wrong with the HTTP. | Use an HTTP/1.1 library. |
| `unknown_host` | The server doesn't go by that name. | Set [`host_name`](server.md#with-caddy). |
| `web_page` | It came from a web page. | Have the page ask your app, and the app ask Hemolith. |

## Logging in and permissions

| Code | What happened | What to do |
| --- | --- | --- |
| `not_logged_in`, `bad_login_header`, `bad_login_name` | There's no login, or it isn't written the right way. | See [logging in](http.md#logging-in). |
| `bad_login` | The name or the password is wrong. It doesn't say which. | Check both. |
| `unknown_database` | There's no such database, or this login can't use it. | Check the name and the roles. |
| `missing_permission` | This login may not do that. | If it should, give one of its roles the [permission](users.md#permissions). A login that may only read can't send a `write_id`, so leave it out of requests that only read. **Never take it off a change.** |
| `not_allowed` | This login can't manage users or databases that way. | Use an admin. |

## Managing users

| Code | What happened | What to do |
| --- | --- | --- |
| `unknown_action`, `bad_permission`, `too_many_listed` | The request isn't written the right way. | See [every action](users.md#every-action). |
| `name_taken`, `name_empty`, `name_too_long` | The name won't do. | Choose another, of up to 128 bytes. |
| `password_too_short`, `password_too_long` | The password won't do. | Send another. For anybody's but your own, you can leave it out, and Hemolith makes one. |
| `unknown_user`, `unknown_role` | There's none, or this manager can't see it. | Look at the lists. |
| `last_admin` | It would remove the last admin. | Make another one first. |
| `not_a_manager`, `maker_cannot_hand_out` | That user can't hand out roles, or its manager can't hand out this one. | See [managers](users.md#managers). |

## Too much for one request

| Code | What happened | What to do |
| --- | --- | --- |
| `out_of_time` | It ran past its time limit. A change may only have been waiting for others. | **A change:** send it again exactly as it was, with the same `write_id` and a longer `time_limit_ms`. **A read:** send a longer `time_limit_ms`, narrow it down, or add an index. |
| `work_limit`, `memory_limit` | It needs more work or memory than one request may use. | Narrow it down, or do it in parts. |
| `too_many_rows` | A `select` gives more rows than `row_limit` or the server's own limit. | Use `limit`. |
| `row_too_big`, `reply_too_big` | One row of the answer, or the whole answer to a write with a `write_id`, is too big. | Select less. |
| `answer_too_big` | The part of the answer that has to go out at once needs more memory than there is for all answers. | Select less in each row. |
| `write_too_large` | It changes too much at once. | Do it in parts. |

**A request that runs short of work or memory may be tried again another way** before it's refused. A read is tried up to 3 times, and a change up to 4. Each try has the whole limit on work and memory, but the time limit covers all of them together. If somebody changes the structure of the database meanwhile, a change starts again from the beginning.

If a write with a `write_id` goes over the limit on work, memory or rows, that refusal is kept. Use a new ID after you've changed it.

## Busy

Wait a second, or as long as the `Retry-After` header says. Then look at the error again:

- **It [has your request's name](http.md#naming-a-request), and `maybe_done` is `false`:** this try changed nothing. Send the same thing again, with the same `write_id`. An earlier try that you never heard back from may have worked.
- **It doesn't have the name:** nobody knows whether a change happened. Do what rule 1 [at the top](#error-codes) says. `too_many_connections` and `head_too_slow` never have the name, and `stopping` doesn't always.

| Code | What happened |
| --- | --- |
| `too_busy`, `too_many_connections`, `too_many_bodies`, `memory_busy` | Too much is going on at once, or one database has as many requests as it may have. |
| `answers_busy` | Clients aren't reading their answers fast enough, and those take too much memory. See if it's [one of yours](http.md#good-manners-for-a-client). |
| `structure_busy`, `management_busy` | Somebody else is changing the structure or the users, or a disk is holding that up. |
| `head_too_slow`, `request_too_slow` | The request took too long to arrive. |
| `cache_busy` | Every page in memory is in use. If it goes on, give the server more [memory](server.md#memory). |
| `stopping` | The server is stopping. |

## Trouble on the server

Someone has to look at the server, and [its log](server.md#the-log) says more.

| Code | What happened | What to do |
| --- | --- | --- |
| `database_unavailable` | The database is still being opened, its disk has just failed, or it can't be opened. This try changed nothing. | Send exactly the same request again in a moment, with the same `write_id` if it had one. If it goes on, see [if something goes wrong](server.md#if-something-goes-wrong-with-a-database). |
| `maybe_saved`, `database_stopped` | The disk failed while a change was being saved. **Nobody knows whether it happened.** | Send it again with the same `write_id`, or look. Then check the disk. |
| `disk_full` | The disk is full. | Make room on the disk. A small delete may still work. If `maybe_done` is `true`, find out what became of your change. |
| `disk_error` | The disk refused something. | Check the disk. |
| `not_saved` | A change to the users, the roles or the list of databases couldn't be saved. After that, even a list can get this until the server knows what's on its disk. If `maybe_done` is `true`, nobody knows whether the change was saved. If you were making a database, it can also be a kind of disk where Hemolith wasn't tested, and then the words say so. | Check the disk, or see [which disks](server.md#which-disks). Then [look at the lists](users.md#if-you-dont-hear-back) before you send it again. |
| `damaged_reply` | A saved answer to an earlier change is damaged. **Nobody knows whether your change happened.** | [Look first](changes.md#when-you-cant-ask). |
| `temporary_file_damaged` | A change to the structure sorted something on the disk, and the disk gave back something else. Nothing was changed. | Check the disk, and send it again. |
| `damaged`, `damaged_page`, `damaged_entry` | Something that was saved makes no sense any more. | Don't write to it. Keep a copy of the folder. |
| `saved_without_answer` | **The change happened,** but the server couldn't write its answer. | Don't send it again. |
| `broken_answer`, `broken_storage`, `no_users`, `impossible` | That's a mistake in Hemolith. | Please report it. |
| `random_failed`, `no_randomness` | The computer gave no random numbers. | Restart the server. |
| `file_full` | The database has as many pages as it can ever have. | Split it into two databases. |
| `ids_run_out` | The server has used every number it has for users and roles. | Set up a new server. |
