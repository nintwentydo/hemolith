# Changing data

There are three ways to change data: `insert`, `update` and `delete`. **Everything in one request happens together, or none of it does.** A request can have thousands of steps. Its [size](http.md#limits) is the limit.

<!-- data: shipments -->

The examples start with the same [five warehouses and six shipments](queries.md) as the page about asking questions.

## Add a row

```sql
insert into Shipment set
  number = 7,
  origin = one(Warehouse where name = 'Perth'),
  destination = one(Warehouse where name = 'Sydney'),
  cost = 2100
```

*1 row changed.*

- Each `insert` adds one row. For more, write more of them in one request.
- **Set a reference with `one(…)`,** or with the ID of the row. If the reference can point at [several tables](tables.md#pointing-at-several-tables), an ID has to come with its table: `{"table": "Parcel", "id": "…"}`. If `one(…)` finds no row, or more than one, the whole request is refused.
- A field you leave out gets its default. If it has none, it has to be optional.

## Change rows

```sql
update Shipment set cost = cost + 50 where origin.name = 'Sydney'
```

*3 rows changed.*

- **An update changes every row that matches.** If nothing matches, that's fine too, and the answer says 0.
- The right-hand side sees the row as it was before. So `set cost = weight, weight = cost` swaps the two.
- To clear an optional field, set it to `null`.

**When you mean one row, say `one`.** Then the request is refused unless exactly one matches:

```sql
update one Shipment set cost = 800 where cost = 550
```

```text
Refused: not_one
update one has to match exactly one Shipment, and it matched 2. Nothing was changed.
```

Every `update` and `delete` needs a `where`, so that nobody changes a whole table by accident. If you do mean every row, write `where true`.

## Delete rows

```sql
delete one from Shipment where number = 7
```

*1 row changed.*

A delete can be refused because other rows still point at what would go:

```sql
delete one from Warehouse where name = 'Brisbane'
```

```text
Refused: delete_blocked
Rows still point at what this deletes: 1 in Shipment, through origin and 1 in Shipment, through destination.
```

Delete those rows first, in the same request if you like. Or change [the rule on the reference](tables.md#what-happens-on-a-delete), so that they go too.

The number of rows changed only counts the rows that your request named. It leaves out the ones that went with them because of a rule.

## Several steps at once

Put `;` between the steps. Each one sees what the ones before it did. If the last one is a `select`, you get its answer:

```sql
-- $inspection = 10
-- $cost = 900
update one Shipment set cost = $cost where exists(inspections where number = $inspection);
select sum(cost) as total from Shipment where origin.name = 'Sydney'
```

*1 row changed.*

| total |
| --- |
| 2200 |

If any step fails, none of them happen. Here the second one does, so Darwin isn't there afterwards:

```sql
insert into Warehouse set name = 'Darwin';
update one Shipment set cost = 0 where number = 99
```

```text
Refused: not_one
update one has to match exactly one Shipment, and it matched 0. Nothing was changed.
```

```sql
select count(*) as darwins from Warehouse where name = 'Darwin'
```

| darwins |
| --- |
| 0 |

Requests that change things act as if they ran one at a time. Nobody ever sees one half done.

### Only if it's still true

A transaction is one request. You can't open one, look at something, think about it in your app, and then finish. Send the condition along with the change instead.

Say two people take the last item from a shelf at the same moment. Put the check in the `where`, and use `one`:

```sql
create table Product (name text unique, stock int check (stock >= 0));
insert into Product set name = 'Bolt', stock = 1;
update one Product set stock = stock - 1 where name = 'Bolt' and stock > 0
```

*2 rows changed.*

```sql
update one Product set stock = stock - 1 where name = 'Bolt' and stock > 0
```

```text
Refused: not_one
update one has to match exactly one Product, and it matched 0. Nothing was changed.
```

The first request gets the item. The second is refused, and anything else in it is undone.

### Rows that need each other

A new row's ID isn't in the answer, and a later step can't refer to "the row I just added". Find it by a unique field, as `one(Warehouse where name = 'Darwin')` does. Or make the ID in your app and use it twice:

```sql
-- $id = {"id": "019b7e00-0000-7000-8000-000000000001"}
insert into Warehouse set id = $id, name = 'Darwin';
insert into Shipment set number = 8, cost = 400, origin = $id, destination = one(Warehouse where name = 'Perth')
```

*2 rows changed.*

It has to be a UUIDv7, and one that this table has never used.

## If you don't hear back

A connection can break after a change is saved and before you hear about it. If you send it again, it might happen twice. If you don't, it might not have happened at all.

**So give each change an ID of its own, a `write_id`, the first time you send it.** Then sending exactly the same request to the same database again is safe. It happens once, and you get the first answer back.

The ID is a UUIDv7, which has the time in it. If you try this example, make a new one and use it in both requests, because the one here is too old by now. In Python 3.14 that's `uuid.uuid7()`.

<!-- to: /query -->
```json
{"database": "shipping", "query": "insert into Warehouse set name = 'Hobart'", "write_id": "019b7e00-0000-7000-8000-0000000000aa"}
```

```json
{"changed":1,"complete":true}
```

Send exactly the same thing again. It says that it changed a row, and there's still only one Hobart:

<!-- to: /query -->
```json
{"database": "shipping", "query": "insert into Warehouse set name = 'Hobart'", "write_id": "019b7e00-0000-7000-8000-0000000000aa"}
```

```json
{"changed":1,"complete":true}
```

- Make a new UUIDv7 for each change, with the time it has now. **Keep it with the change until you get an answer with `"complete":true`, or an error with `"settled":true`.** Keep it even if your program restarts.
- Give each try a new name, in a `Hemolith-Request` header. **Only go by an answer that [has that name](http.md#naming-a-request).** Any other one can be about something else.
- Send exactly the same request again: the same login, address, database, query, parameters, `row_limit` and `read_only`. Only `time_limit_ms` can be different.
- **The ID only counts in one database.** If you send the change to another one, it can happen there too. The same goes for a database that was removed and made again, or put back from an older copy.
- If anything else is different, the answer says nothing about your change, whether it's `write_id_reused`, another refusal or a success.
- **A refusal with `"settled":true` is kept too.** The same ID gets the same refusal, even if the change would work by now.
- **An ID is good for a day from the time that's in it,** and not from when you first sent it. After that it can be refused with `write_id_too_old`, because nobody can tell any more whether the change happened. An ID from more than a day ahead is refused as well.
- If the server's clock was far ahead and has been put right, even new IDs can get `write_id_too_old` for a while. Don't leave the ID out to get around that.

### What an error tells you

First make sure that the answer [is yours](http.md#naming-a-request). Then look at the code for these four:

- `saved_without_answer`: **the change happened.** Don't send it again.
- `write_id_reused`: another request had this ID before, and that one may have happened. Send that one again, exactly as it was. If you don't have it any more, [look at the data](#when-you-cant-ask).
- `write_id_too_old` and `damaged_reply`: the server can't tell any more whether it happened. [Look at the data](#when-you-cant-ask).

**For every other error,** two marks say what became of your change:

| `settled` | `maybe_done` | What it means | What to do |
| --- | --- | --- | --- |
| `true` | `false` | It didn't happen, and with this ID it never will. | Fix the problem, and send it with a new ID. |
| `false` | `false` | **This try** changed nothing. If you'd sent it before and never heard back, that try may have worked. | Wait, or put right what was in the way, such as the login. Then send exactly the same thing again with the same ID. |
| `false` | `true` | **Nobody knows whether it happened.** | Send it again with the same ID to find out. |

If no answer comes, if it stops halfway, or if it doesn't have your request's name, that counts as the last row. A whole answer ends with `"complete":true`. A whole error has both marks.

**Only send a different request with a new ID in two cases:** an error said `"settled":true`, or this was your first try and `maybe_done` was `false`. In both, the answer has to have your request's name. Otherwise the change could happen twice.

### When you can't ask

If the change had no `write_id`, you can't find out by sending it again. For [a few errors](#what-an-error-tells-you) that doesn't help even with an ID.

Look at the data then. That doesn't always give an answer:

- A new row with a unique number is easy to find. A sum that went up by 50 isn't, because somebody else could have done that too.
- The change can still be on its way in when you look.
- It can have happened, and then somebody else changed it back.

**So "it isn't there" doesn't mean that it never happened.** Only make the change again if you can rule all of that out, or if doing it twice does no harm.

## Adding a lot of rows

**Put many rows in each request.** The server waits for the disk once for each request, so a thousand rows in one request are much quicker than a thousand requests. Send the values as parameters:

```sql
-- $a = "Albury"
-- $b = "Cairns"
-- $c = "Dubbo"
insert into Warehouse set name = $a;
insert into Warehouse set name = $b;
insert into Warehouse set name = $c
```

*3 rows changed.*

- A request can have 256 KB of text and 10,000 parameters. [Limits](http.md#limits) has the rest.
- **Each request happens as a whole, but several requests don't.** If something stops you halfway, the earlier ones are saved. Give each one a `write_id`, and keep a note of which are done.
- **Give each request more time.** While a lot is being saved, a change can wait a long time for the ones before it. It gets 30 seconds, unless [the server's settings](server.md#settings) say something else or you send a longer `time_limit_ms`.
- **If you do get `out_of_time`, send the same request again with the same ID** and a longer `time_limit_ms`. Don't split it up or change anything else, unless you know that none of your tries happened.
