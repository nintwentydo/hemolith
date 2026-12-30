# Talking to Hemolith over HTTP

This is what a client in any language needs to know. The Blood library and the Python test client both follow it.

**There's no encryption.** The password goes with every request, so only use this on the same machine or a private network. For anything else, put something that encrypts, such as Caddy, in front of the server, and use an HTTP library that checks certificates.

## A request

Send `POST /query` to port 7654, as HTTP/1.1, with these headers:

| Header | Value |
| --- | --- |
| `Host` | An IP address, `localhost`, or a name the server has been told about |
| `Authorization` | HTTP Basic: the word `Basic`, then `name:password` as UTF-8 in base64. In the name only, write `%` as `%25` and `:` as `%3A`. |
| `Content-Type` | `application/json` |

`POST /structure` takes the same request. It's for commands that change the structure and have more text than `/query` allows. `GET /health` needs no login and gives `{"status":"up"}`.

The body is one JSON object. A field it doesn't know, or one that's there twice, is refused.

| Field | Needed | What it is |
| --- | --- | --- |
| `database` | yes | The database's name |
| `query` | yes | The text of the request, which can hold several statements with `;` between them |
| `parameters` | no | An object, such as `{"cost": 500}`. Leave the `$` off the names. |
| `write_id` | no | A UUIDv7 as text. It makes a write safe to send again. |
| `time_limit_ms` | no | A whole number above 0 |
| `row_limit` | no | A whole number above 0. More rows than this is an error. |

### Parameters

| Sent as | Means |
| --- | --- |
| `null`, `true`, `false` | A missing value, or a boolean |
| `5` | An int. It has to fit in 64 bits with a sign. |
| `12.50` or `1e3` | An exact decimal, because it has a point or an exponent |
| `"text"` | Text that takes the type of whatever it meets in the query, such as a date |
| `{"text": "…"}` | Text that's only ever text |
| `{"int": "5"}`, `{"decimal": "12.50"}`, `{"float": 0.1}` | A number of that type, written as a number or as text |
| `{"boolean": true}` | A boolean |
| `{"bytes": "00ff"}` | Bytes, in hex |
| `{"date": "2026-12-31"}`, `{"time": "09:30:00.5"}` | A date, or a time of day |
| `{"timestamp": "2026-12-31T09:30:00+11:00"}` | A moment. It has to have a time zone. |
| `{"enum": "open"}` | One of an enum's choices |
| `{"json": …}` | Any JSON |
| `{"id": "…"}`, `{"table": "Post", "id": "…"}` | A row |

## An answer that worked

The status is 200, and the body is one JSON object with its fields in this order:

```json
{"columns":[{"name":"number","type":"int"},{"name":"cost","type":"decimal(2)"}],
 "rows":[[1,"12.50"],[2,null]],
 "changed":0,"complete":true}
```

- A request that ends in a change has no `columns` and no `rows`. That isn't the same as finding no rows.
- `changed` is how many rows the request changed.
- **`"complete":true` always comes last, and says that this is all of it.** Without it, part of the answer is missing, however good the rest looks.
- A big answer comes in chunks. HTTP's own ending, the chunk of length 0, has to be there too.
- Skip a field you don't know. A newer server may have added it.

### Types and values

`null` is a missing value, whatever the type.

| Type | In JSON | Example |
| --- | --- | --- |
| `int` | A number. It's text if it's beyond 9,007,199,254,740,991 either way, because JavaScript would round it. | `5`, `"9223372036854775807"` |
| `decimal(2)` | Text, with exactly that many places | `"12.50"` |
| `decimal` | Text, with as many places as each value needs | `"0.125"` |
| `float` | A number: the shortest digits that read back as the same 64-bit float. It's never `-0.0`. | `0.1`, `5` |
| `text`, `enum` | Text | `"open"` |
| `boolean` | `true` or `false` | `true` |
| `bytes` | Hex, in lower case | `"00ff"` |
| `json` | The JSON itself, exactly as it was saved | `{"a": 1.10}` |
| `date`, `time` | Text. A time has a fraction only if it needs one. | `"2026-12-31"`, `"09:30:00.5"` |
| `timestamp` | Text, always in UTC | `"2026-12-31T09:30:00Z"` |
| `id` | Text, or an object if it could be from several tables | `"019b…"`, `{"table":"Post","id":"019b…"}` |
| `list(int)` | An array | `[1,4]` |
| `list(int, text)` | An array of arrays, one for each item | `[[1,"a"],[2,"b"]]` |
| `null` | Always `null` | `null` |

Lists can hold lists. Many JSON readers turn `0.10` into a float and `9223372036854775807` into a rounded number. Read numbers as their digits, then turn them into the type that the column says.

## A refusal

The body is one JSON object with only `error` in it:

```json
{"error":{"code":"unknown_field","message":"Shipment has no 'cosst'. Did you mean 'cost'?",
          "position":{"start":7,"end":12,"line":1,"column":8},
          "details":{"correction":"cost"}}}
```

`code` never changes, so programs can act on it. `message` is for people, and the wording can change. `position` and `details` aren't always there. `start` and `end` count bytes from 0, and `line` and `column` count from 1.

| Status | What it means |
| --- | --- |
| 400 | The request is wrong, and sending it again won't help |
| 401 | The name or password is wrong, or missing |
| 403 | This login isn't allowed to do that |
| 404 | It isn't there |
| 408 | The request took too long to arrive |
| 409 | It doesn't fit what's saved, such as a unique clash |
| 413, 422 | It's over a limit |
| 500 | Something is wrong on the server |
| 503 | Try again soon. `Retry-After` says how many seconds to wait. |

A big answer can fail after some rows have gone. The status was already 200 by then, so the body ends with `"error":{…}` after the rows, with no `complete`, and the connection is cut without HTTP's ending.

## Sending a write again

If a reply never comes, a write may or may not have happened. Give each write a new UUIDv7 as its `write_id`, and send **exactly the same request** again with the same ID. It happens once. Every copy gets the first reply, even if that was a refusal.

- Hemolith remembers an ID for a day.
- The answer to a write with an ID can have up to about 1 MB, because it's saved with the write.
- **A refusal can speak for one copy only.** Say the first copy worked and its reply was lost. The second copy may get `busy` or `bad_login`. That doesn't mean the write didn't happen.

These codes never mean that nothing happened:

| Code | What it means |
| --- | --- |
| `write_id_too_old` | Hemolith may have forgotten this ID |
| `write_id_reused` | The ID came before with a different request or login, and that one may have happened |
| `damaged_reply` | The write came before, but its saved reply can't be read |
| `saved_without_answer` | It worked, but the server couldn't write the answer |
| any other error with status 500 | The server can't be sure what reached the disk |
