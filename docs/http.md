# The HTTP interface

Apps talk to Hemolith over HTTP/1.1, with JSON both ways. Any language with an HTTP library will do. This page is for whoever writes that part of an app.

<!-- data: shipments -->

## Addresses

| Address | Method | What it's for |
| --- | --- | --- |
| `/query` | `POST` | Any request in the query language |
| `/structure` | `POST` | The same, for long texts with only structure commands in them |
| `/manage` | `POST` | [Users, roles and databases](users.md) |
| `/health` | `GET` | `{"status":"up"}`, or `{"status":"partly_up"}` while the server knows of a database that can't be used. It needs no login. |

## Logging in

Every request carries its own login, as HTTP Basic: the user's name and password, joined by a colon, in base64. Every HTTP library can do this.

A name can have any character in it. In the name only, write `:` as `%3A` and `%` as `%25`.

The password isn't hidden on the way. Between two computers, put [something that encrypts](server.md#other-computers) in front.

## Naming a request

**Send a new name with each request, in a `Hemolith-Request` header.** It can have 1 to 64 characters: letters from A to Z, capitals or not, digits and hyphens. So a new UUID will do. The answer has the same header, with the same name.

**An answer without that name isn't yours.** It could be an old answer to something else, from a connection that was used before. Don't use its rows, and don't go by its `settled` or `maybe_done`. **Take it as "nobody knows", and send the same request again with the same `write_id`** and a new name. If the change had no `write_id`, [look at the data](changes.md#when-you-cant-ask) first.

The server leaves the name out if it couldn't read it. That goes for `too_many_connections`, `bad_http`, `head_too_big`, `head_too_slow`, `bad_expectation` and `bad_request_id`, and sometimes for `http_version`, `not_supported` and `stopping`.

The examples here leave the header out, to stay short.

## A request

Send `Content-Type: application/json`, and an object with these fields:

| Field | Needed? | What it is |
| --- | --- | --- |
| `database` | yes | The database's name |
| `query` | yes | The text, with one or more statements |
| `parameters` | no | An object with a value for each `$name` in the text. Leave the `$` off here. |
| `write_id` | no | A UUIDv7 that makes a change [safe to send again](changes.md#if-you-dont-hear-back) |
| `time_limit_ms` | no | How long it may take, in milliseconds. That includes waiting for others. |
| `row_limit` | no | Refuse if any `select` in the request gives more rows than this. It never cuts an answer short. |
| `read_only` | no | `true` refuses the request if anything in it would change data |

<!-- to: /query -->
```json
{"database": "shipping",
 "query": "select number, cost, weight from Shipment where origin.name = $from order by number",
 "parameters": {"from": "Sydney"}}
```

The answer:

```json
{"columns":[{"name":"number","type":"int"},{"name":"cost","type":"int"},{"name":"weight","type":"int"}],"rows":[[1,500,40],[2,500,null],[3,700,12]],"changed":0,"complete":true}
```

## An answer

It's one object, like the one above:

| Field | What it is |
| --- | --- |
| `columns` | The name and type of each column. It's only there if the request ends in a `select`. |
| `rows` | A list of rows, each with one value for each column |
| `changed` | How many rows the steps of the request added, changed or deleted, added up. A row that two steps change counts twice. Rows that go because of [a rule on a reference](tables.md#what-happens-on-a-delete) don't count. |
| `complete` | `true`, and always last |

**Only `"complete":true` means you have the whole answer.** A 200 doesn't, because a big answer starts before the last rows have been read. If it fails part way, it ends with an `error` instead. Throw away the rows you got.

Skip any field you don't know, because a newer server can add some.

## An error

<!-- to: /query -->
```json
{"database": "shipping", "query": "select cosst from Shipment"}
```

```json
{"error":{"code":"unknown_field","message":"Shipment has no 'cosst'. Did you mean 'cost'?","settled":false,"maybe_done":false,"position":{"start":7,"end":12,"line":1,"column":8}}}
```

| Field | What it is |
| --- | --- |
| `code` | A name for programs to act on. [Error codes](errors.md) lists them all. |
| `message` | What's wrong, for people. The wording can change. |
| `settled`, `maybe_done` | [Whether the change happened](changes.md#what-an-error-tells-you). If `maybe_done` isn't there, take it as `true`. |
| `position` | Where in the text. It isn't always there. `start` and `end` count bytes from 0. `line` and `column` count from 1. |
| `details` | More for programs, such as a `correction`. It isn't always there. |

Go by these, and not by the HTTP status. Something between you and the server can make a status of its own.

## Values

| Type | In an answer | As a parameter |
| --- | --- | --- |
| `text` | `"5"` | `{"text": "5"}`, or `"5"` where a text is expected |
| `boolean` | `true` | `true` |
| `int` | `5`, or `"9007199254740993"` past 9,007,199,254,740,991 | `5`, or `{"int": "9007199254740993"}` |
| `decimal` | `"12.50"`, always as text | `12.50`, or `{"decimal": "12.50"}` |
| `float` | `0.1` | `{"float": 0.1}` |
| `date` | `"2026-12-31"` | `{"date": "2026-12-31"}` |
| `time` | `"09:30:00"` | `{"time": "09:30:00"}` |
| `timestamp` | `"2026-12-31T09:30:00Z"`, always in UTC | `{"timestamp": "2026-12-31T20:30:00+11:00"}` |
| `enum` | `"paid"` | `{"enum": "paid"}` |
| `bytes` | `"00ff"` | `{"bytes": "00ff"}` |
| `json` | `{"a": [1, 2]}` | `{"json": {"a": [1, 2]}}` |
| `vector(3)` | `[0.1,-2.0,3e-5]` | `"[0.1, -2, 3e-5]"`, as plain text |
| `id` | `"019b7e00-0000-7000-8000-000000000001"` | `{"id": "019b7e00-0000-7000-8000-000000000001"}` |
| `table_and_id` | `{"table":"Parcel","id":"019b7e00-0000-7000-8000-000000000001"}`. The table is `null` if this login can't see it, and then you can't send it back. | For a reference to several tables, `{"table": "Parcel", "id": "019b7e00-0000-7000-8000-000000000001"}` |
| `list(…)` | `[1, 2]`, or `[["bolt", 2], ["nut", 5]]` with more than one value each | |
| a missing value | `null` | `null` |

- **Plain text takes the type of whatever it meets in the query.** So `"2026-12-31"` works as a date, and `"12.50"` as an exact number. Say the type when nothing in the query shows it.
- **Look at a column's type before you read its values.** In an `int` column, big numbers come as text, and in a `decimal` column all of them do, because many languages would round them.
- **Dates and times have one form.** Write the seconds even if they're 0, and a `T` between a date and a time. `"09:30"` is refused.
- If your JSON library turns `12.50` into a `float`, send `{"decimal": "12.50"}`.
- **Inside a `json` value, numbers come back just as you sent them.** JavaScript and some others round whole numbers past 9,007,199,254,740,991, so put those in quotes. A name can't be there twice in one object, and a number with more digits than an `int` or a `float` can give back is refused.
- **Read a vector's numbers as you'd read a `float`.** If you keep them as 32-bit floats, round each one after you've read it. Then you have exactly what was saved.
- If you get a type you don't know, stop with a clear message. A newer server can have more types.

All of them at once:

<!-- to: /query -->
```json
{"database": "shipping",
 "query": "select $a as a, $b as b, $c as c, $d as d, $e as e, $f as f, $g as g, $h as h, $i as i, $j as j, $k as k from Warehouse where name = 'Perth'",
 "parameters": {"a": {"text": "5"}, "b": true, "c": {"int": "9007199254740993"}, "d": 12.50, "e": {"float": 0.1},
  "f": {"date": "2026-12-31"}, "g": {"time": "09:30:00"}, "h": {"timestamp": "2026-12-31T20:30:00+11:00"},
  "i": {"bytes": "00ff"}, "j": {"json": {"a": [1, 2]}}, "k": null}}
```

```json
{"columns":[{"name":"a","type":"text"},{"name":"b","type":"boolean"},{"name":"c","type":"int"},{"name":"d","type":"decimal(2)"},{"name":"e","type":"float"},{"name":"f","type":"date"},{"name":"g","type":"time"},{"name":"h","type":"timestamp"},{"name":"i","type":"bytes"},{"name":"j","type":"json"},{"name":"k","type":"null"}],"rows":[["5",true,"9007199254740993","12.50",0.1,"2026-12-31","09:30:00","2026-12-31T09:30:00Z","00ff",{"a": [1, 2]},null]],"changed":0,"complete":true}
```

## Limits

A request that goes over one is refused, and that try changes nothing. Time is different, because it can run out just as a change is being saved. So go by [the marks](changes.md#what-an-error-tells-you), as with any error. The ones with a plain name are [settings](server.md#settings), which whoever runs the server can change.

| Limit | Value | Name |
| --- | --- | --- |
| Body of a request to `/query` | 8 MB | `max_body_bytes` |
| Text of a query | 256 KB | `hemolith.query.MAX_TEXT_BYTES` |
| Words, values and symbols in a query | 100,000 | `hemolith.query.MAX_TOKENS` |
| Body of a request to `/structure` | 16 MB | `max_structure_body_bytes` |
| Text sent to `/structure` | 8 MB | `hemolith.query.MAX_STRUCTURE_BYTES` |
| Body of a request to `/manage` | 1 MB | `max_manage_body_bytes` |
| Parameters | 10,000 | `hemolith.wire.MAX_PARAMETERS` |
| Time for a request that doesn't say | 30 seconds | `time_limit_ms` |
| Most time that a request can ask for | 10 minutes | `max_time_limit_ms` |
| Rows in an answer | 10,000,000 | `rows` |
| One row of an answer | 8 MB | `hemolith.wire.MAX_ROW_BYTES` |
| Answer to a write with a `write_id` | 1 MB | `hemolith.wire.MAX_SAVED_BYTES` |
| One saved value | 1 MB | `hemolith.value.MAX_VALUE_BYTES` |
| Numbers in a vector | 16,000 | `hemolith.value.MAX_VECTOR` |
| One saved row | 1,114,112 bytes | `hemolith.value.MAX_ROW_BYTES` |
| Fields in a table. Ones you've dropped still count, and a change of type can use another. | 4,096 | `hemolith.schema.MAX_SLOTS` |
| Name of a table or field | 63 letters | `hemolith.schema.MAX_NAME_BYTES` |
| Name of a user, role or database | 128 bytes | `hemolith.access.MAX_NAME_BYTES` |
| Shortest password | 20 characters | `hemolith.access.MIN_PASSWORD_CHARACTERS` |

## Good manners for a client

- **Keep connections open and use them again.** Send the next request after you have the whole answer to the last one.
- **Read each answer as it comes.** Until you do, a big one takes memory that all clients share. When that runs out, others get `answers_busy`.
- **Don't close your sending side early.** The server takes that as leaving. It stops what it was doing for you, usually within a tenth of a second, and nothing changes. A change that was already being saved still happens.
- **Don't send `Origin` or `Sec-Fetch-Site`.** Browsers add those, and requests from web pages are refused.
- **Give every write a `write_id`,** and send it again only if it has one. Changes to users, roles and databases can't have one, and [have rules of their own](users.md#if-you-dont-hear-back).
- **[Give every request a new name](#naming-a-request),** and only go by an answer that has it.

`hemolith/wire/README.md` in the repository has the rest of the detail, such as every status.
