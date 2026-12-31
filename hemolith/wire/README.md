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
| `/manage` | `POST` | One change to users, roles or databases, or a list of them. See [managing](#managing-users-roles-and-databases). The body can be up to 1 MB. |
| `/health` | `GET` | `{"status":"up"}` if the server is up and every database can be used, as far as it knows. `{"status":"partly_up"}` if a database is still being opened, or something is wrong with a disk. The server's log usually says what. A disk that stops answering while a database is in use doesn't show here. Both have the HTTP status 200, because starting the server again wouldn't help. It needs no login. `HEAD` gets the same headers, and no body. |

## Headers

| Header | What it has to be |
| --- | --- |
| `Host` | An IP address, `localhost`, or a name in the server's settings |
| `Content-Type` | `application/json` |
| `Authorization` | HTTP Basic. Every request needs it. |
| `Content-Length`, or `Transfer-Encoding: chunked` | One of the two, as usual |
| `Hemolith-Request` | A new name for each request, of 1 to 64 letters, digits or hyphens. The answer has the same one. You can leave it out, but **don't send a write without one**. See [below](#naming-a-request). The examples leave it out to stay short. |

- **Speak HTTP/1.1.** Connections can be used again, and a refusal doesn't always close one. Follow the `Connection` header.
- **Open a connection when you have something to send, not ahead of time.** A quiet one gets closed after 60 seconds. If the headers of a request with a right name and password haven't arrived within 10 seconds of opening it, it's closed then, whatever else it did.
- **Keep your side open until you have the whole answer.** Closing the side you send on counts as leaving, even if you could still read. The server stops the request when it notices, and then you get no answer. A quick read may be answered before that, and a change may still have happened.
- **Look for an answer while you send a long body.** A refusal can come before all of it has gone. If one does, stop sending, read it, and don't use that connection again. If you go on, the server closes it within a few seconds, and on some systems you lose the answer then.
- **Wait for the answer before you send the next request.** If you send 64 KB or more after a request to `/manage`, the server also takes it that you've left.
- **Don't send `Origin` or `Sec-Fetch-Site`.** Browsers add those, and the server refuses requests from web pages.
- Don't compress the body.
- **An answer to `HEAD` has no body, and that goes for refusals too.** There's one exception: a refusal from before the first letter of the request has arrived, because the server can't know then that it's a `HEAD`. A server with no room for another connection waits a tenth of a second for that letter, and then sends `too_many_connections` whether or not you've asked for anything. The connection closes after a refusal like that.

### Naming a request

Send `Hemolith-Request` with a new name each time. **An answer is only yours if it has the same name.** Without that, it could be an old answer to something else, from a connection that was used before or from something between you and the server.

**An answer that doesn't name your write settles nothing,** whatever `settled` and `maybe_done` say in it. Nobody knows whether the write happened, just as if no answer had come. With a `write_id`, send it again with the same ID and a new name. Without one, look at the data first. If you believe such an answer instead, a write can happen twice or get lost.

Refusals and `/health` have the name too. It isn't part of a saved answer, so a write that's sent again gets the name it was sent with this time. Only these refusals can come without it, because the server hadn't read it:

| Refusal | Why it has no name |
| --- | --- |
| `too_many_connections` | The server never read the request. |
| `bad_http`, `head_too_big`, `head_too_slow`, `bad_expectation` | It couldn't read the headers. |
| `http_version`, `not_supported`, `stopping` | Sometimes it couldn't read the headers. Otherwise they have the name. |
| `bad_request_id` | The name itself was refused. |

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
| `vector(3)` | `[0.1,-2.0,3e-5]` | `"[0.1, -2, 3e-5]"` |
| `null` | `null` | `null` |

**In a parameter:**

- **Text on its own takes the type of whatever it meets in the query.** `"2026-12-31"` works as a date, an exact number, an enum's choice or an ID. To say a type, use an object with one key.
- A number with a point or an exponent is a `decimal`, read exactly as it's written. If your JSON library only writes floats, send `{"decimal": "12.50"}`.
- **`-0.0` loses its minus sign,** as a `decimal` and as a `float`. `{"json": -0.0}` keeps it.
- **Dates and times have one form.** Write seconds even if they're 0, put a `T` between a date and a time, and give a time zone as `Z` or like `+11:00`. So `"09:30"` is refused, and `"09:30:00"` is right.
- **A vector goes as plain text, in quotes.** It's read as one where it meets a vector field: when it's saved, or in `distance`. Each number is read as a 64-bit float, and then rounded to a 32-bit one. Minus zero becomes zero, and so does a number that's too close to zero for 32 bits.
- A list or any other object is refused. To send JSON, use `{"json": …}`. That's never a vector.
- **JSON comes back exactly as you sent it, or it's refused.** It's refused if most programs would lose part of it: a name that's there twice in one object, or a number with more digits than an `int` or a `float` can keep. Put such a number in quotes.

**In an answer:**

- **Look at the column's type before you read a value.** An `int` past 9,007,199,254,740,991 either way comes as text, because many languages would round it. A `decimal` always comes as text.
- A missing value is `null`, whatever the column's type.
- `decimal(2)` means every value has 2 places. Plain `decimal` means each has as many as it needs.
- `vector(3)` means every value is a list of 3 numbers. Each is the shortest decimal that gives its 32-bit float. **Read it as a 64-bit float first, and then round it to 32 bits.** Sending back what you got changes nothing.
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

**Read answers as soon as they come.** One that you haven't read takes memory that all clients share. If too much of it is taken, a request that's writing an answer over 1 MB gets `answers_busy`. A write never gets that once it's saved, and neither does a change to users, roles or databases.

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

`settled` and `maybe_done` answer that, **but only in an answer that [names your request](#naming-a-request).** In any other, they say nothing about your write. They're never both true.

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
| Anything that doesn't [name your request](#naming-a-request) | It isn't your answer. Send the write again, with the same ID. | It isn't your answer. **Not safe. It may have happened.** Look at the data first. |
| `"complete":true` | It's done. | It's done. **Sending it again would do it twice.** |
| An error with `settled` | It didn't happen, and it never will with this ID. | This never comes. |
| An error with neither mark | Safe to send again, with the same ID | This try changed nothing, so it's safe. If you'd already sent it before and never heard back, that one may have happened. |
| An error with `maybe_done` | Send it again with the same ID to find out. If it's marked **look first** below, that won't help, so look at the data. | **Not safe. It may have happened.** Look at the data first. |
| No answer, a cut-off one, or your own time ran out | Safe to send again, with the same ID | **Not safe. It may have happened.** Look at the data first. |

A request that only reads is always safe to send again. An answer that doesn't name it isn't its answer either, so don't use the rows in it.

## Managing users, roles and databases

Send one JSON object to `/manage`. It has an `action`, and the fields that go with it:

```sh
curl -u 'ann:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"action": "create_user", "user": "app"}' http://127.0.0.1:7654/manage
```

```json
{"password":"MADE_PASSWORD","complete":true}
```

**Keep that password. It's never shown again.** Hemolith makes one unless you send your own, and only keeps a hash of it.

- **One request makes one change,** and all of it happens or none. An answer means it's saved, and it works for every request that starts from then on.
- **Once you have the answer to `replace_password` or `remove_user`, the old password doesn't let anything new in.** The server also looks again at a request that it had let in before that, once all of it has arrived and once more if it had to wait for its turn. If the password has been replaced by then, it doesn't run. It gets `bad_login`, or the refusal for something else that's wrong with it.
- **A request that has passed its last look goes on to its end, and can still save what it changes.** That look comes just before it runs, so it may only start to run after you have your answer. Replacing a password with the same one stops nothing.
- **What a login may do in a database is looked at once,** when all of the request has arrived. If you take a role or a permission away after that, the request goes on without noticing, even if it was still waiting for its turn.
- Only one change is made at a time. The others wait a second for their turn, and then get `management_busy`. A list only has to wait if users or roles keep changing while it's being made, or after the server's disk failed.
- Admins can do all of this. A manager can only make ordinary users, and look after the ones it made. It can only hand out the roles that an admin put on its list, and it can't replace its own password. Everyone else is refused with `not_allowed`.
- A manager who names a user, role or database that it can't manage gets the same answer as if there were none. There's one exception: `name_taken` tells it that a user has that name.

| Action | Fields it needs | Fields it can have | What comes back | If you send it again |
| --- | --- | --- | --- | --- |
| `create_user` | `user` | `kind`, `roles`, `password` | `password`, unless you sent one | `name_taken` |
| `replace_password` | `user` | `password` | `password`, unless you sent one | Yours again, or another new one. If the first request can still arrive later, its password wins. For your own password, see [below](#your-own-password). |
| `remove_user` | `user` | | `removed`: the user's name, and those of everyone a manager made, who go with it | `unknown_user` |
| `give_role` | `user`, `role` | | | the same |
| `take_role` | `user`, `role` | | | the same |
| `allow_handing_out` | `user`, `role` | | | the same |
| `stop_handing_out` | `user`, `role` | | `taken_from`: the users this manager made who had the role, and lose it | the same, with nobody in it |
| `create_role` | `role` | | | `name_taken` |
| `remove_role` | `role` | | | `unknown_role` |
| `grant` | `role`, `permissions` | | | the same |
| `revoke` | `role`, `permissions` | | `still_allowed_by`: other permissions of the role that allow the same thing | the same |
| `list_users` | | | `users` | the same |
| `list_roles` | | | `roles` | the same |
| `create_database` | `database` | | | `name_taken` |
| `remove_database` | `database` | | | `unknown_database` |
| `list_databases` | | | `databases` | the same |

| Field | What it is |
| --- | --- |
| `user`, `role`, `database` | A name: any text of 1 to 128 bytes |
| `kind` | `ordinary`, `manager` or `admin`. It's `ordinary` if you leave it out, and can't be changed later. |
| `roles` | A list of names, up to 1,000. For a manager it's what it can do itself. What it can hand out is another list. |
| `password` | At least 20 characters, and up to 1,024 bytes |
| `permissions` | A list of 1 to 1,000. See below. |

**Removing a database can't be undone.** Requests that are using it can finish, and no new ones can start.

### Permissions

| Permission | What it allows |
| --- | --- |
| `{"allow": "read", "database": "shop", "table": "Order"}` | Reading one table. It can also be `add`, `change` or `delete`, and the last two allow reading too. |
| `{"allow": "read", "database": "shop", "all_tables": true}` | The same for every table in the database, and those made later |
| `{"allow": "structure", "database": "shop"}` | Changing the structure of the database |
| `{"allow": "export", "database": "shop"}` | Exporting the database |
| `{"allow": "export", "all_databases": true}` | Exporting every database, and those made later |

You always have to say `all_tables` or `all_databases`. If you leave out how far a permission goes, it's refused.

A permission belongs to a table, and not to its name. If the table is dropped, a new one with the same name starts with none. The same goes for databases.

### The lists

- A user is `{"name":"app","kind":"ordinary","roles":["orders"],"made_by":"keeper"}`. `made_by` is only there if a manager made it. A manager also has `hands_out`, its list of roles.
- A role is `{"name":"orders","permissions":[…]}`. Managers see the names of the roles they can hand out, and no `permissions`.
- They're in the order they were made. Admins get everything, and managers get only their own users.

### Example: a program that makes logins

A secrets manager can make a login for each app and remove it later. Give it a manager's login, so it never has to have an admin's. An admin sends these once, and gives it the password that comes back:

```json
{"action": "create_role", "role": "orders"}
{"action": "grant", "role": "orders", "permissions": [{"allow": "add", "database": "shop", "table": "Order"}, {"allow": "read", "database": "shop", "all_tables": true}]}
{"action": "create_user", "user": "keeper", "kind": "manager"}
{"action": "allow_handing_out", "user": "keeper", "role": "orders"}
```

From then on it can make a user with that role, replace its password, and remove it:

```sh
curl -u 'keeper:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"action": "create_user", "user": "app-7f3a", "roles": ["orders"], "password": "made-by-the-keeper-7f3a"}' http://127.0.0.1:7654/manage
```

```json
{"complete":true}
```

```sh
curl -u 'keeper:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"action": "replace_password", "user": "app-7f3a", "password": "made-by-the-keeper-91cc"}' http://127.0.0.1:7654/manage
```

```json
{"complete":true}
```

```sh
curl -u 'keeper:PASSWORD' -H 'Content-Type: application/json' \
  -d '{"action": "remove_user", "user": "app-7f3a"}' http://127.0.0.1:7654/manage
```

```json
{"removed":["app-7f3a"],"complete":true}
```

### If you don't hear back

There's no `write_id` here, because keeping an answer would mean keeping a password. If an answer has `maybe_done`, or none comes, the change may have happened.

**If nobody else changes the same users, roles and databases, send it again.** The table above says what to expect if it had happened. Your own password is [different](#your-own-password).

- **If someone else might, look at the lists first,** and only send what's still missing. A change goes by the name, so sending it again does it to whoever has that name by then. It can also undo what someone did since, such as giving back a role that was just taken away. It's safest if only one program looks after each name.
- **`name_taken` after `create_user`:** the user may be yours from the first try. If nothing else makes users with that name, use `replace_password` to get a password that works.
- **You may get `not_saved` for a while,** even for a list. The server doesn't know yet what's on its disk, so it can't give a sure answer. It keeps trying to find out.

### Your own password

**Always choose it yourself, and keep both until you know which one works.** This is for admins, because nobody else can replace their own. If Hemolith makes it and the answer gets lost, nobody has the new one, and the old one may not work any more. Then only another admin can help.

If you don't hear back:

1. Try the new one, with any request. If it works, you're done.
2. If it gets `bad_login`, send the change again with the old one.
3. If that isn't confirmed either, wait a second and go back to 1. The first try may still have been going on, or the server may have started again and found it on its disk.

## Error codes

These come from the server itself, from reading the request and from opening or saving a database, and a few are shared by all of Hemolith. Running a query has codes of its own, such as `unknown_field`.

- **soon**: wait a second, or as long as `Retry-After` says, and send it again. Only these have that header.
- **fix it**: the same request would be refused again.
- **same ID**: nobody knows whether the write happened. If it had a `write_id`, send it again with the same one, and you'll find out. If it had none, look at the data first. All of these have `maybe_done`.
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
| 400 | `missing_request_field` | There's no `database` or no `query`, or a field that the action needs is missing. | fix it |
| 400 | `unknown_request_field` | It has a field that requests don't have, or that the action doesn't. | fix it |
| 400 | `repeated_request_field` | It has a field twice. | fix it |
| 400 | `bad_request_field` | A field has the wrong type, a limit isn't above 0, or `kind` isn't one of the three. | fix it |
| 400 | `bad_write_id` | The `write_id` isn't a UUIDv7. | fix it |
| 400 | `write_id_too_new` | The time in the `write_id` is more than a day ahead. Check your clock. | fix it |
| 400 | `time_limit_too_long` | The `time_limit_ms` is over the server's most. | fix it |
| 400 | `not_supported` | It has a `transaction`. | fix it |
| 400 | `not_read_only` | It was sent as `read_only`, and has a statement that would change something. | fix it |
| 400 | `unknown_action` | `/manage` has no action of that name. | fix it |
| 400 | `bad_permission` | A permission isn't one of [these](#permissions), or doesn't say how far it goes. | fix it |
| 400 | `name_empty` | A new user, role or database has no name. | fix it |
| 400 | `name_too_long` | A new name is over 128 bytes. | fix it |
| 400 | `password_too_short` | A new password has under 20 characters. | fix it |
| 400 | `password_too_long` | A new password is over 1,024 bytes. | fix it |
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
| 403 | `not_allowed` | This login can't manage that. | fix it |
| 403 | `missing_permission` | The login may not do this. If it sent the same write before, that one may have happened. | fix it |
| 404 | `unknown_database` | There's no database of that name that this login can use. It doesn't say whether there's one it can't use. | fix it |
| 404 | `unknown_table` | A permission names a table that the database doesn't have. | fix it |
| 404 | `unknown_user` | There's no user of that name that this login can manage. | fix it |
| 404 | `unknown_role` | There's no role of that name that this login can hand out. | fix it |
| 404 | `unknown_path` | There's no such path. | fix it |
| 405 | `wrong_method` | The path doesn't take this method. See `Allow`. | fix it |
| 408 | `head_too_slow` | The headers took over 10 seconds to arrive, or weren't there 10 seconds after the connection was opened. | soon |
| 408 | `request_too_slow` | The whole request took over 30 seconds to arrive. | soon |
| 409 | `write_id_too_old` | The `write_id` is from so long ago that the server has forgotten it. | look first |
| 409 | `write_id_reused` | The `write_id` came before with something else: another query, parameters, database or login. That write may have happened. | look first |
| 409 | `name_taken` | There's already a user, role or database with that name. | fix it |
| 409 | `last_admin` | It would remove the last admin. | fix it |
| 409 | `not_a_manager` | Only a manager can be allowed to hand out roles. | fix it |
| 409 | `maker_cannot_hand_out` | A manager made this user, and can't hand out that role itself. | fix it |
| 409 | `delete_blocked` | Other rows still point at what would go. See [below](#a-delete-thats-blocked). | fix it |
| 413 | `body_too_big` | The body is over the path's limit. | fix it |
| 415 | `wrong_content_type` | The `Content-Type` isn't `application/json`. | fix it |
| 415 | `compressed_body` | The body is compressed. | fix it |
| 417 | `bad_expectation` | `Expect` has something other than `100-continue`. | fix it |
| 422 | `out_of_time` | It ran past its time limit. A longer `time_limit_ms` may help. | fix it |
| 422 | `too_many_rows` | The answer has more rows than `row_limit`. | fix it |
| 422 | `too_many_parameters` | It has more than 10,000 parameters. | fix it |
| 422 | `too_many_listed` | `roles` or `permissions` has more than 1,000 in it. | fix it |
| 422 | `row_too_big` | One row of the answer is over 8 MB. | fix it |
| 422 | `answer_too_big` | The part of the answer that has to go out at once takes more memory than there is for all answers. Select less in each row. | fix it |
| 422 | `reply_too_big` | The answer to a write with a `write_id` is over 1 MB. | fix it |
| 431 | `head_too_big` | The headers are over 16 KB, or there are more than 64. | fix it |
| 500 | `maybe_saved` | The disk failed while the write was being saved. | same ID |
| 500 | `database_stopped` | The database stopped because its disk failed, and an earlier try of this write may have been saved before that. | same ID |
| 500 | `not_kept` | The write was refused, and the refusal couldn't be saved. An earlier try may have worked. | same ID |
| 500 | `damaged_reply` | The write came before, but its saved answer is damaged. | look first |
| 500 | `saved_without_answer` | **The write happened,** but the server couldn't write its answer. That's a mistake in Hemolith. | look first |
| 501 | `not_supported` | The server doesn't know the method or the transfer encoding. | fix it |
| 503 | `database_unavailable` | The database is being opened, or its disk has just failed. If there's no `Retry-After`, it can't be opened until someone looks at the server. | soon |
| 503 | `lost_request` | The server lost track of the request. That's a mistake in Hemolith. | fix it |
| 503 | `broken_answer` | The server couldn't write the answer. That's a mistake in Hemolith. | fix it |
| 503 | `too_many_connections` | Every connection is in use. | soon |
| 503 | `too_many_bodies` | There's no room to read another request yet. | soon |
| 503 | `structure_busy` | Another `/structure` request is running. | soon |
| 503 | `memory_busy` | Other requests are using too much of the memory. | soon |
| 503 | `answers_busy` | Answers that other clients haven't read yet are using too much of the memory. | soon |
| 503 | `too_busy` | Too many requests are running, or this database has as many as one database may have. | soon |
| 503 | `cache_busy` | Every page of the database that's in memory is being used. If it goes on, the server needs more memory. | soon |
| 503 | `management_busy` | Other changes to users, roles or databases took too long. | soon |
| 503 | `structure_changed` | The structure kept changing while the request was starting. | soon |
| 503 | `not_saved` | The server's disk failed, or still hasn't recovered from an earlier failure. Or it's a kind of disk where the server doesn't make databases, and then the words say so. This try changed nothing. | fix it |
| 503 | `ids_run_out` | The server has used every number it has for users and roles. | fix it |
| 503 | `random_failed` | The server's machine gave no random numbers to make a password from. | fix it |
| 503 | `no_users` | The server couldn't get at its users. That's a mistake in Hemolith. | fix it |
| 503 | `stopping` | The server is stopping. | soon |
| 505 | `http_version` | It isn't HTTP/1.1. | fix it |
| 507 | `disk_full` | The server's disk is full. Someone has to make room on it first. Deleting rows still works, and so does dropping a table or an index, in a request that doesn't add anything. | fix it |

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

**A change to the structure that saved rows don't fit** says which ones in the detail `misfits`:

- `table` is the table they're in, and `count` is how many there are.
- `first` has the IDs of up to 10 of them, lowest first.
- For a new unique rule there's `pairs` instead. Each one is two rows with the same values: the one with the lowest ID, then one that repeats it. `count` is how many rows repeat another.
- A login that can't read the table gets neither `first` nor `pairs`.

## What's still going to change

- **Queries.** Until the parts of Hemolith are joined, only the stand-in's made-up queries work. The codes for errors in real queries will be listed with the query language.
- **`transaction`,** once a transaction can go over several requests.
