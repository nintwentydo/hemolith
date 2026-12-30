# Talking to Hemolith over HTTP

This is everything a client needs, in any language. `hemolith/server/checks/readme.py` runs the examples and checks the tables, so they match the code.

> Hemolith isn't finished. [What's still going to change](#whats-still-going-to-change) is at the end.

The examples use `hemolith/server/stand_in`. It's a server with no database behind it that answers a few made-up queries, such as `who`. A real server takes the same requests, with real queries in them.

## A first request

```sh
curl -u 'ann:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"database": "shop", "query": "who"}' http://127.0.0.1:7654/query
```

```json
{"columns":[{"name":"name","type":"text"}],"rows":[["ann"]],"changed":0,"complete":true}
```

## Paths

| Path | Method | For |
| --- | --- | --- |
| `/query` | `POST` | Any request. Its text can be up to 256 KB, and its body up to 8 MB. |
| `/structure` | `POST` | The same, for text up to 8 MB that changes the structure, such as loading a whole one. The body can be up to 16 MB. One runs at a time, and the login has to be allowed to change the structure. |
| `/health` | `GET` | `{"status":"up"}` if the server is up. It needs no login. |

## Headers

| Header | What it has to be |
| --- | --- |
| `Host` | An IP address, `localhost`, or a name in the server's settings |
| `Content-Type` | `application/json` |
| `Authorization` | HTTP Basic. Every request needs it. |
| `Content-Length`, or `Transfer-Encoding: chunked` | One of the two, as usual |
| `Hemolith-Request` | Only if you like: a name for this request, of 1 to 64 letters, digits or hyphens. The answer has the same one. |

- **Speak HTTP/1.1.** Connections can be used again, and a refusal doesn't always close one. Follow the `Connection` header.
- **Keep your side open until you have the whole answer.** Closing the side you send on counts as leaving, even if you could still read. The server stops the request and you get no answer. A write may still have happened.
- **Don't send `Origin` or `Sec-Fetch-Site`.** Browsers add those, and the server refuses requests from web pages.
- Don't compress the body.

### Naming a request

Send `Hemolith-Request` with a new name each time, and you can be sure that an answer belongs to the request you're waiting on. Refusals and `/health` have it too. It isn't part of a saved answer, so a write that's sent again gets the name it was sent with this time.

Three kinds of refusal can't have it:

- **The headers couldn't be read:** `bad_http`, `head_too_big`, `head_too_slow`, `bad_expectation`, and sometimes `http_version`, `not_supported`, `body_too_big` and `stopping`.
- **They were never read:** `too_many_connections`.
- **The name itself was refused:** `bad_request_id`.

### Logging in

HTTP Basic is `name:password` in base64, and the first colon ends the name. So **in the name only**, write `:` as `%3A` and `%` as `%25`. Any other `%` there is refused. Send the password exactly as it is. Both are UTF-8.

This is the user `sales:east`:

```sh
curl -u 'sales%3Aeast:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"database": "shop", "query": "who"}' http://127.0.0.1:7654/query
```

```json
{"columns":[{"name":"name","type":"text"}],"rows":[["sales:east"]],"changed":0,"complete":true}
```

The password isn't hidden on the way. Only use another address than `127.0.0.1` behind something that encrypts.

## A request

```json
{"database": "shop", "query": "add 5", "parameters": {"cost": 12.50, "placed": {"date": "2026-12-31"}},
 "write_id": "WRITE_ID", "time_limit_ms": 5000, "row_limit": 1000}
```

| Field | Needed? | What it is |
| --- | --- | --- |
| `database` | yes | The database's name |
| `query` | yes | The text, which can have several statements |
| `parameters` | no | An object with a value for each `$name` in the text. Leave the `$` off here. Up to 10,000. |
| `write_id` | no | A UUIDv7 that lets a write be sent again without happening twice. See [sending a write again](#sending-a-write-again). |
| `time_limit_ms` | no | Time for waiting for a turn, running and sending the answer. It's 30 seconds if you leave it out, and can be up to 10 minutes. |
| `row_limit` | no | Refuse if the answer has more rows than this. It never cuts an answer short. |
| `read_only` | no | `true` refuses the request with `not_read_only` if any statement would change something. None of it runs then. |
| `transaction` | no | Kept for later. A request that has it is refused. |

A field that's unknown, or there twice, is refused.

## Values

| Type | In an answer | As a parameter |
| --- | --- | --- |
| `text` | `"5"` | `{"text": "5"}` |
| `boolean` | `true` | `true` or `{"boolean": true}` |
| `int` | `5` | `5` or `{"int": "5"}` |
| `int` | `"9007199254740993"` | `9007199254740993` or `{"int": "9007199254740993"}` |
| `decimal` | `"12.50"` | `12.50` or `{"decimal": "12.50"}` |
| `float` | `0.1` | `{"float": 0.1}` or `{"float": "0.1"}` |
| `date` | `"2026-12-31"` | `{"date": "2026-12-31"}` |
| `time` | `"09:30:00.5"` | `{"time": "09:30:00.5"}` |
| `timestamp` | `"2026-12-31T09:30:00Z"` | `{"timestamp": "2026-12-31T09:30:00Z"}` or `{"timestamp": "2026-12-31T20:30:00+11:00"}` |
| `enum` | `"paid"` | `{"enum": "paid"}` |
| `bytes` | `"00ff"` | `{"bytes": "00ff"}` |
| `json` | `{"a": [1, 2]}` | `{"json": {"a": [1, 2]}}` |
| `id` | `"019b7e00-0000-7000-8000-000000000001"` | `{"id": "019b7e00-0000-7000-8000-000000000001"}` |
| `table_and_id` | `{"table":"Post","id":"019b7e00-0000-7000-8000-000000000001"}` | `{"table": "Post", "id": "019b7e00-0000-7000-8000-000000000001"}` |
| `null` | `null` | `null` |

**In a parameter:**

- **Text on its own takes the type of whatever it meets in the query.** `"2026-12-31"` works as a date, an exact number, an enum's choice or an ID. To say a type, use an object with one key.
- A number with a point or an exponent is a `decimal`, read exactly as it's written. If your JSON library only writes floats, send `{"decimal": "12.50"}`.
- **Dates and times have one form.** Write seconds even if they're 0, put a `T` between a date and a time, and give a time zone as `Z` or like `+11:00`. So `"09:30"` is refused, and `"09:30:00"` is right.
- A list or any other object is refused. To send JSON, use `{"json": …}`.
- **JSON comes back exactly as you sent it, or it's refused.** It's refused if most programs would lose part of it: a name that's there twice in one object, or a number with more digits than an `int` or a `float` can keep. Put such a number in quotes.

**In an answer:**

- **Look at the column's type before you read a value.** An `int` past 9,007,199,254,740,991 either way comes as text, because many languages would round it. A `decimal` always comes as text.
- A missing value is `null`, whatever the column's type.
- `decimal(2)` means every value has 2 places. Plain `decimal` means each has as many as it needs.
- Timestamps come in UTC. Times and timestamps go down to a microsecond, and leave out a fraction that's 0.
- An `id` is always text. A `table_and_id` is always an object, for a reference that could be to several tables.
- **`{"table":null,"id":"…"}` means that the row is in a table this login can't see.** The answer doesn't say which. This login can't send that reference back as a parameter, because a reference to several tables has to name its table.
- **Refuse an answer that has a type you don't know.** Later versions of Hemolith can add column types. Give a clear message that names the type, and don't guess what the values mean.
- `list(int)` is `[1,2,3]`. `list(text, int)` is a list of small rows: `[["bolt",2],["nut",5]]`. Lists can have lists in them.

## An answer

| Field | When it's there | What it is |
| --- | --- | --- |
| `columns` | when the request ends by reading | A list of `{"name", "type"}`. Names can repeat. |
| `rows` | with `columns` | A list of rows, each with one value for each column. It's `[]` if nothing was found. |
| `changed` | unless it failed | How many rows were added, changed or deleted |
| `complete` | only when everything worked | `true`, and always last |
| `error` | when it failed | See below. It's always last. |

A request that ends in a change has no `columns` or `rows`:

```sh
curl -u 'ann:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"database": "shop", "query": "change 3"}' http://127.0.0.1:7654/query
```

```json
{"changed":3,"complete":true}
```

Skip any field you don't know, because a newer server can add some.

### Is it all there?

**Only `"complete":true` at the end means you have the whole answer.** A 200 doesn't, because it's sent with the first rows, before the rest has been read.

- An answer of up to 256 KB waits until it's finished. If it fails, you get an ordinary error with its own HTTP status, and no rows.
- A bigger one goes out in chunks. If it fails part way, the rows stop, `"error":{…}}` follows them, and the connection closes without HTTP's last chunk. So most HTTP libraries report a broken answer. **Throw those rows away.** The error says whether anything changed, like any other.
- If it just stops, with no `complete` and no `error`, the connection broke. Nobody can tell from that whether the request changed anything.

With a `write_id` the whole answer is always held until the write is saved.

## An error

```sh
curl -u 'ann:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"database": "shop", "query": "fail after 2"}' http://127.0.0.1:7654/query
```

```json
{"error":{"code":"made_to_fail","message":"This query always fails.","settled":false,"maybe_done":false,"position":{"start":0,"end":4,"line":1,"column":1},"details":{"correction":"rows"}}}
```

| Field | Always there? | What it is |
| --- | --- | --- |
| `code` | yes | A name for programs to act on. It never changes. |
| `message` | yes | What's wrong and how to fix it, for people. The wording can change. |
| `settled` | yes | `true` if the write didn't happen, and with this `write_id` it never will |
| `maybe_done` | yes | `true` if nobody knows whether this request changed anything |
| `position` | no | Where in the query text. `start` and `end` count bytes from 0, and `end` is just past it. `line` and `column` count from 1. |
| `details` | no | An object with more for programs, such as `correction` |

### Did the write happen?

`settled` and `maybe_done` answer that. They're never both true.

| `settled` | `maybe_done` | What it means |
| --- | --- | --- |
| `true` | `false` | **The final answer for this write.** It didn't happen, and with this `write_id` it never will. |
| `false` | `false` | **This try** changed nothing. It says nothing about earlier tries of the same write. |
| `false` | `true` | Nobody knows whether this request changed anything. |

- **Only `settled` lets you forget a write that you've sent more than once.** `maybe_done` speaks for one try. Say the first try got no answer, and the second got `too_busy`. The second changed nothing, but the first may have worked.
- Only a write with a `write_id` can be settled, because the server keeps its answer.
- If `maybe_done` is missing, take it as `true`.
- **Go by these marks, and not by the HTTP status.** An error with `maybe_done` is a 500, apart from `write_id_too_old`, and nothing else is. But something between you and the server can make a status of its own, and once rows have gone out the status is a 200 already.

## Sending a write again

A connection can break after a write is saved and before you hear about it. **To be able to send a write again, give it a `write_id` the first time.**

- Make a new UUIDv7 for each write, with today's time in it. Keep it with the write until you have an answer, even if your program restarts.
- The same ID with the same write gets the first answer again, byte for byte, and the write doesn't happen again. It has to come from the same login, to the same path, with the same `database`, `query`, `parameters`, `row_limit` and `read_only`. The order of the parameters doesn't matter, and `time_limit_ms` can change.
- The same ID with anything else is refused with `write_id_reused`.
- **An error from running the query is kept too,** and the same ID always gets it again. Those are the ones with `settled`. If you've fixed what it clashed with, send it with a new ID.
- **Until you hear `settled` or get a whole answer, keep the ID.** Any other error is about one try, and an earlier one may have happened.
- A login that can't change anything in the database can't send a `write_id`, even with a query that only reads.
- The answer can be up to 1 MB. Select less at the end if it's longer.

| What you got | The write had a `write_id` | It didn't |
| --- | --- | --- |
| `"complete":true` | It's done. | It's done. **Sending it again would do it twice.** |
| An error with `settled` | It didn't happen, and it never will with this ID. | This never comes. |
| An error with neither mark | Safe to send again, with the same ID | This try changed nothing, so it's safe. If you'd already sent it before and never heard back, that one may have happened. |
| An error with `maybe_done` | Send it again with the same ID to find out. If it's marked **look first** below, that won't help, so look at the data. | **Not safe. It may have happened.** Look at the data first. |
| No answer, a cut-off one, or your own time ran out | Safe to send again, with the same ID | **Not safe. It may have happened.** Look at the data first. |

A request that only reads is always safe to send again.

## Error codes

These come from the server itself and from reading the request, and a few are shared by all of Hemolith. Running a query has codes of its own, such as `unknown_field`.

- **soon**: wait a second, or as long as `Retry-After` says, and send it again. Only these have that header.
- **fix it**: the same request would be refused again.
- **look first**: the write may have happened, and sending it again won't tell you. Look at the data before you do anything. All of these have `maybe_done`, apart from `write_id_reused`: that request surely changed nothing, but the write that had the ID first may have happened.

**The marks in the error always count for more than this table.** Any code can come as a 500 with `maybe_done`, if a failure struck while a write was being saved.

| Status | Code | What happened | Send it again? |
| --- | --- | --- | --- |
| 400 | `bad_http` | It isn't valid HTTP. | fix it |
| 400 | `bad_target` | The request line has a whole address in place of a path. | fix it |
| 400 | `repeated_header` | A header that matters is there twice. | fix it |
| 400 | `bad_request_id` | `Hemolith-Request` is there twice, or isn't 1 to 64 letters, digits or hyphens. | fix it |
| 400 | `bad_chunks` | The body isn't valid chunked encoding. | fix it |
| 400 | `bad_json` | It isn't valid JSON, or a `json` parameter isn't. | fix it |
| 400 | `bad_utf8` | It isn't valid UTF-8. | fix it |
| 400 | `json_too_deep` | The JSON has more than 128 levels. | fix it |
| 400 | `json_name_twice` | A `json` parameter has the same name twice in one object. | fix it |
| 400 | `json_int_too_big` | A `json` parameter has a whole number that doesn't fit an `int`. Put it in quotes. | fix it |
| 400 | `json_too_many_digits` | A `json` parameter has a number that a `float` can't keep exactly. Put it in quotes. | fix it |
| 400 | `missing_request_field` | There's no `database` or no `query`. | fix it |
| 400 | `unknown_request_field` | It has a field that requests don't have. | fix it |
| 400 | `repeated_request_field` | It has a field twice. | fix it |
| 400 | `bad_request_field` | A field has the wrong type, or a limit isn't above 0. | fix it |
| 400 | `bad_write_id` | The `write_id` isn't a UUIDv7. | fix it |
| 400 | `write_id_too_new` | The time in the `write_id` is more than a day ahead. Check your clock. | fix it |
| 400 | `time_limit_too_long` | The `time_limit_ms` is over the server's most. | fix it |
| 400 | `not_supported` | It has a `transaction`. | fix it |
| 400 | `not_read_only` | It was sent as `read_only`, and has a statement that would change something. | fix it |
| 400 | `bad_parameter` | A parameter is a list, or an object that doesn't say a type. | fix it |
| 400 | `bad_parameter_name` | A parameter has no name, or its name starts with `$`. | fix it |
| 400 | `repeated_parameter` | A parameter is there twice. | fix it |
| 400 | `wrong_type` | A parameter's value isn't written as text or a number. | fix it |
| 400 | `bad_text` | A parameter isn't written the way its type has to be. | fix it |
| 400 | `overflow` | A number is too big for its type. | fix it |
| 400 | `underflow` | A float is too small to hold. | fix it |
| 400 | `inexact` | A number has more digits than its type can hold. | fix it |
| 400 | `out_of_range` | A date or time is outside what its type can hold. | fix it |
| 400 | `no_time_zone` | A timestamp has no time zone. | fix it |
| 400 | `too_long` | A `json` parameter is over 1 MB. | fix it |
| 401 | `not_logged_in` | There's no `Authorization` header, or it isn't Basic. | fix it |
| 401 | `bad_login_header` | The header isn't `name:password` in base64. | fix it |
| 401 | `bad_login_name` | The name has a `%` that isn't `%3A` or `%25`. | fix it |
| 401 | `password_too_long` | The password is over 1,024 bytes. | fix it |
| 401 | `bad_login` | The name or the password is wrong. It doesn't say which. | fix it |
| 403 | `unknown_host` | The server doesn't go by the name in `Host`. | fix it |
| 403 | `web_page` | It came from a web page. | fix it |
| 403 | `missing_permission` | The login may not do this. If it sent the same write before, that one may have happened. | fix it |
| 404 | `unknown_database` | There's no database of that name that this login can use. It doesn't say whether there's one it can't use. | fix it |
| 404 | `unknown_path` | There's no such path. | fix it |
| 405 | `wrong_method` | The path doesn't take this method. See `Allow`. | fix it |
| 408 | `head_too_slow` | The headers took over 10 seconds to arrive. | soon |
| 408 | `request_too_slow` | The whole request took over 30 seconds to arrive. | soon |
| 409 | `write_id_too_old` | The `write_id` is from so long ago that the server has forgotten it. | look first |
| 409 | `write_id_reused` | The `write_id` came before with something else: another query, parameters, database or login. That write may have happened. | look first |
| 409 | `delete_blocked` | Other rows still point at what would go. See [below](#a-delete-thats-blocked). | fix it |
| 413 | `body_too_big` | The body is over the path's limit. | fix it |
| 415 | `wrong_content_type` | The `Content-Type` isn't `application/json`. | fix it |
| 415 | `compressed_body` | The body is compressed. | fix it |
| 417 | `bad_expectation` | `Expect` has something other than `100-continue`. | fix it |
| 422 | `out_of_time` | It ran past its time limit. A longer `time_limit_ms` may help. | fix it |
| 422 | `too_many_rows` | The answer has more rows than `row_limit`. | fix it |
| 422 | `too_many_parameters` | It has more than 10,000 parameters. | fix it |
| 422 | `row_too_big` | One row of the answer is over 8 MB. | fix it |
| 422 | `reply_too_big` | The answer to a write with a `write_id` is over 1 MB. | fix it |
| 431 | `head_too_big` | The headers are over 16 KB, or there are more than 64. | fix it |
| 500 | `damaged_reply` | The write came before, but its saved answer is damaged. | look first |
| 500 | `saved_without_answer` | **The write happened,** but the server couldn't write its answer. That's a mistake in Hemolith. | look first |
| 501 | `not_supported` | The server doesn't know the method or the transfer encoding. | fix it |
| 503 | `broken_answer` | The server couldn't write the answer. That's a mistake in Hemolith. | fix it |
| 503 | `too_many_connections` | Every connection is in use. | soon |
| 503 | `too_many_bodies` | There's no room to read another request yet. | soon |
| 503 | `structure_busy` | Another `/structure` request is running. | soon |
| 503 | `memory_busy` | Other requests are using too much of the memory. | soon |
| 503 | `too_busy` | Too many requests are running. | soon |
| 503 | `structure_changed` | The structure kept changing while the request was starting. | soon |
| 503 | `stopping` | The server is stopping. | soon |
| 505 | `http_version` | It isn't HTTP/1.1. | fix it |
| 507 | `disk_full` | The server's disk is full. Someone has to make room on it first. | fix it |

The limits here are what the server starts with. Its settings can change most of them.

### A delete that's blocked

```sh
curl -u 'ann:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"database": "shop", "query": "blocked"}' http://127.0.0.1:7654/query
```

```json
{"error":{"code":"delete_blocked","message":"Other rows still point at this one.","settled":false,"maybe_done":false,"details":{"blockers":[{"table":"Order","field":"customer","count":12,"first":["019b7e00-0000-7000-8000-000000000001","019b7e00-0000-7000-8000-000000000002"]}],"hidden_blockers":true}}}
```

- `blockers` has an entry for each field that points at a row that would go. `count` is how many rows do, and `first` has the IDs of a few.
- `hidden_blockers` is `true` if there are more, in tables that this login can't read.
- `blockers_left_out` is only there when the list is too long to send. It's how many entries are missing.

## What's still going to change

- **Queries.** Until the parts of Hemolith are joined, only the stand-in's made-up queries work. The codes for errors in real queries will be listed with the query language.
- **`transaction`,** once a transaction can go over several requests.
