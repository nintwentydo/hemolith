# The Blood client library

`hemolith.client` lets a Blood program talk to a Hemolith server. `hemolith/client/driver/readme.py` runs every example on this page, so they match the code.

> **Nothing is encrypted.** Blood has no encryption that's ready to rely on yet. So the library only connects to the same machine, unless you say otherwise. See [another machine](#another-machine).

For any other language, [the format](../wire/README.md) has everything a client needs. For the command line, there's [a tool](../cli/README.md).

Hemolith isn't finished. The examples use `hemolith/server/stand_in`, a server with no database behind it that answers a few made-up queries, such as `rows 2`. [A real server](../program/README.md) takes the same calls, with real queries in them.

## A whole program

`package.blood`:

```blood
Package {
    name: "shop"
    entry: "shop.main"
    caps: [.Clock, .Env, .Fs, .Net, .Process, .Random, .Scheduler, .Stdio]
    deps: [
        Dep { name: "hemolith.client", caps: [.Clock, .Fs, .Net, .Process, .Random, .Scheduler] },
        Dep { name: "hemolith.value", caps: [] },
        Dep { name: "hemolith.wire", caps: [] },
    ]
}
```

`main.blood`:

```blood
namespace shop

pub fn main() needs { std.sys.Env, std.sys.Stdio, std.sys.Random, std.sys.Clock, std.sys.Net, std.sys.Dns, std.sys.Poll } {
    let password = hemolith.client.Password.new(std.sys.Env.var("SHOP_PASSWORD") ?? "")
    let settings = hemolith.client.Settings { user: "ann", password, database: "shop" }
    let db = hemolith.client.Client.new(settings) catch { e => { std.sys.Stdio.eprintln(e.message); return } }
    defer hemolith.client.Client.close(move db)

    let found = db.read(hemolith.client.Ask { query: "select rows 2" }) catch { e => { std.sys.Stdio.eprintln(e.message); return } }
    let .Some(table) = found.answer.table else { return }
    std.sys.Stdio.write_out("It has ${table.row_count()} rows.\n") ?? ()
}
```

```
It has 2 rows.
```

One `Client` can be shared by every thread. It keeps its connections open and uses them again. The rest of the examples have a client called `db`.

## What you can ask for

| Call | For | What you get |
| --- | --- | --- |
| `db.read(ask)` | Reading. It holds the whole answer. | `Found`, with `answer` |
| `db.read_each(ask) { row => … }` | Reading an answer of any size, a row at a time | `Last`, with how many rows there were |
| `db.write(ask)` | Changing rows | `Done`, with `answer` and the `write_id` |
| `db.change_structure(ask)` | Changing the structure, which can have more text | the same |
| `db.manage(change)` | [Users, roles and databases](#users-roles-and-databases) | `Managed` |

One `Ask` can hold several statements with `;` between them. All of them happen, or none do.

### Reading

Every statement has to start with `select`. The library checks that before it sends anything, and the server checks again.

A value has its own type, so nothing is lost on the way, apart from one thing: **a JSON `null` in a `json` column comes back as a missing value.** A missing one is `.Value(.Missing)`, whatever its column's type is.

**Check how many cells there are first.** `cells[1]` stops the whole program if a row has fewer than you expect.

```blood
let found = db.read(hemolith.client.Ask { query: "select rows 3" })?
let .Some(table) = found.answer.table else { return }
let i: u64 = 0
while table.row(i) is .Some(cells) {
    i += 1
    if cells.len() > 5 && cells[1] is .Value(.Text(name)) && cells[5] is .Value(.Int(quantity)) { print("$name has $quantity") }
}
```

```
customer number 0 has 0
customer number 1 has 1
customer number 2 has 2
```

### Reading a big answer

`read` holds up to 64 MB, and `most_answer_bytes` changes that. `read_each` never holds more than a piece of the answer and its longest row. A row costs the same either way, so choose by how big the answer can get.

**The rows count for nothing unless `read_each` returns.** A connection can break part way, so don't act on them before then.

```blood
let total: i64 = 0
let too_big = false
let last = db.read_each(hemolith.client.Ask { query: "select rows 100000" }) { row =>
    if row.cells().len() > 5 && row.cells()[5] is .Value(.Int(quantity)) {
        total = total.checked_add(quantity) catch { _ => { too_big = true; total } }
    }
    .GoOn
}?
if too_big { print("The total is too big") } else { print("${last.rows} rows, and $total in all") }
```

```
100000 rows, and 24950000 in all
```

Give back `.Stop` to end early. Then `last.stopped` is true, and there may have been more.

### Writing

**A write happens once, however often it has to be sent.** Each one gets an ID, and the server remembers it for a day.

```blood
let done = db.write(hemolith.client.Ask { query: "change 3" })?
print("${done.answer.changed} rows changed")
```

```
3 rows changed
```

### Parameters

Never build a query by pasting values into its text. Put `$name` in the text and send the value beside it, without the `$`.

- `.Plain("…")` is text that takes the type of whatever it meets, so it works for a date, an enum's choice or an ID.
- `.Value(…)` has a settled type. Only a `.Vector(…)` goes as text, so it has to meet a vector field.

```blood
let parameters: Vec<hemolith.wire.Parameter> = [
    hemolith.wire.Parameter { name: "city", value: .Plain("Perth") },
    hemolith.wire.Parameter { name: "count", value: .Value(.Int(5)) },
]
let found = db.read(hemolith.client.Ask { query: "select echo", parameters })?
let .Some(table) = found.answer.table else { return }
if table.columns().len() > 1 { print("${table.columns()[1].name} is an ${table.columns()[1].kind.name()}") }
```

```
count is an int
```

## Users, roles and databases

`db.manage` makes one change, or asks for a list. [The format's page](../wire/README.md#managing-users-roles-and-databases) says what each one does and who may do it.

```blood
let _ = db.manage(.CreateRole { role: "orders" })?
let _ = db.manage(.Grant { role: "orders", permissions: [.Rows { action: .Read, database: "shop", table: .Some("Order") }] })?
let made = db.manage(.CreateUser { user: "app", kind: .Ordinary, roles: ["orders"], password: .None })?
if made is .Password(password) { print("Hemolith made a password of ${password.len()} characters") }
if db.manage(.ListUsers)? is .Users(users) { for u in users { print("${u.name}, ${u.kind.name()}, with ${u.roles.len()} of the roles") } }
```

```
Hemolith made a password of 32 characters
ann, admin, with 0 of the roles
app, ordinary, with 1 of the roles
```

**Keep a password that Hemolith made.** It's never shown again, and it's plain text here, so leave it out of logs.

**A change has no ID, so the library never sends it again once it may have happened.** It ends as `.Unknown` instead, and `can_ask_again()` is false. Look at the lists before you send it again, because someone else may have changed the same names since. [If you don't hear back](../wire/README.md#if-you-dont-hear-back) has the details, and your [own password](../wire/README.md#your-own-password) needs more care. A list is only a read, so it's tried again like any other.

No change needs a database, so a client that does nothing else can leave it out of its settings:

```blood
let settings = hemolith.client.Settings { user: "ann", password: hemolith.client.Password.new("not her password") }
let keeper = hemolith.client.Client.new(settings)?
defer hemolith.client.Client.close(move keeper)
```

## When it doesn't work

Every error has an `ending`. Look at that first.

| `ending` | What it means |
| --- | --- |
| `.Refused` | The server said no, or the library did before it sent anything. Nothing changed. |
| `.NoAnswer` | Nothing changed, but there's no answer either. It couldn't connect, or a read was cut off. |
| `.Unknown` | **A write or a change may or may not have happened.** For a write, `write_id` says which. |

The library already tries again when that could help: up to 6 times, for up to a minute. So don't put a loop of your own around it. A change to users, roles or databases is only tried again if it surely did nothing. After a refusal that needs someone to step in first, such as a database that can't be opened, it doesn't try again.

**If `e.happened` is true, the write surely happened, and only its answer is missing.** It still ends as `.Unknown`. Don't send it again as a new write. The codes are `saved_without_answer` and `unknown_column_type`, but go by `e.happened`: a broken reply can have the same codes and prove nothing.

**A write that meets a full server on every try ends as `.Unknown`, and not as `.Refused`.** The code is `too_many_connections`. A server with no free connection answers before it has read which request it's answering, and an old answer from a proxy would look the same. So the library waits longer between those tries, half a minute or more in all. A change to users, roles or databases ends the same way on the first try.

```blood
let ended = try db.write(hemolith.client.Ask { query: "refuse" })
if ended is .Err(e) {
    match e.ending {
        .Refused => print("Nothing changed: ${e.code}"),
        .NoAnswer => print("Nothing changed. Try later."),
        .Unknown => print(if e.happened { "It happened. Only its answer is missing." } else { "Nobody knows yet" }),
    }
}
```

```
Nothing changed: refused
```

**After a write ends as `.Unknown`, send exactly the same write again with the same ID** to find out, within a day. If `e.can_ask_again()` is false, that won't help, so look at the data. To be able to ask even if your program stops halfway, make the ID yourself and save it first. `write_id_is_new` says that it has never been sent, so a server that can't be reached means `.NoAnswer`. **Leave it out when you send the write again**, or a write that happened can look as if it didn't:

```blood
let id = std.Uuid.v7() catch { _ => return }
// Save the ID beside the work it belongs to. Then:
let ask = hemolith.client.Ask { query: "change 1", write_id: .Some(id), write_id_is_new: true }
let ended = try db.write(ask)
if ended is .Err(e) && e.can_ask_again() {
    // Later on, and as often as you like:
    ask.write_id_is_new = false
    let done = db.write(ask)?
    print("It happened, once. ${done.answer.changed} changed.")
}
```

### Codes

`code` never changes, so a program can act on it. If the server said what was wrong, it's [the server's](../wire/README.md#error-codes), and `refusal` has everything it said. For `db.manage` it's the server's code with the library's own words, because something on the way could have put a password in the server's. The library has these codes of its own:

| Code | What happened |
| --- | --- |
| `no_connection` | It couldn't connect. |
| `lost_connection` | The connection closed before a reply came. |
| `incomplete_answer` | The connection closed part way through the reply. |
| `no_reply_in_time` | The reply didn't come, or didn't end, in time. |
| `bad_answer` | What came back wasn't from Hemolith. It's often a proxy's own error page. |
| `unknown_column_type` | The answer has a type of column that this version doesn't know. A newer one may. |
| `wrong_reply` | The reply was to another request, or didn't say which one it was to. For a write, even a refusal like that isn't believed. |
| `over_most_answer_bytes` | The answer is over `most_answer_bytes`. Use `read_each`. |
| `no_database` | Neither the settings nor the request named a database. Nothing was sent. |
| `unknown_refusal` | The server refused a change with a code that this version doesn't know. A newer one may. |
| `not_a_read` | `read` got something that doesn't only read. Nothing was sent. |
| `bad_settings` | A setting is empty or out of range, or `total_ms` is too short for one try. |
| `bad_address` | The address isn't an IP address or a host name. |
| `unprotected_address` | The address isn't this machine. |
| `no_randomness` | The machine gave no random numbers, so there was no ID. Nothing was sent. |

## Settings

Only `user` and `password` have to be there.

| Setting | Starts as | What it is |
| --- | --- | --- |
| `database` | `""` | Where requests go, unless they name another. One of the two has to be there, apart from `db.manage`. |
| `address`, `port` | `"127.0.0.1"`, 7654 | Where the server is |
| `allow_unprotected` | false | See [another machine](#another-machine) |
| `time_limit_ms` | 30,000 | How long the server may work on a request that doesn't say |
| `extra_wait_ms` | 5,000 | How much longer than that to wait for the reply. One that's still arriving then gets as long again. |
| `connect_ms` | 5,000 | How long to wait for a connection. Looking up a name isn't part of it. |
| `tries` | 6 | The most times to send one request |
| `total_ms` | 60,000 | The most time for all of them. It has to be at least `time_limit_ms` and `extra_wait_ms` together. A request with a longer limit of its own gets enough for one try. |
| `first_wait_ms`, `longest_wait_ms` | 50, 2,000 | The waits between tries. Each can be twice as long as the one before, and is a random time between half of that and all of it. The server can ask for longer. While the server is full, they start at `longest_wait_ms` and go up to 8 times that. |
| `most_answer_bytes` | 67,108,864 | The biggest answer that `read` holds |
| `idle_connections`, `idle_ms` | 8, 30,000 | How many open connections to keep, and for how long. Each takes a place on the server. The connection that a change had is always closed |

**Your password can't be printed by accident.** `Password` has no way to turn into text, and no error ever has it.

## Another machine

The password and all the data would travel where anyone on the way can read and change them. So connect through something on this machine that encrypts, such as an SSH tunnel.

On a private network that you trust, `allow_unprotected: true` lets it connect directly. Only then can `address` be a host name, because whoever runs the names on a network decides where one leads.
