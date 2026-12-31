# The command-line tool

`hemolith-cli` sends requests to a Hemolith server and shows the answers. It also looks after the server's [users, roles and databases](#users-roles-and-databases). `hemolith/cli/checks/checks.py` runs every example on this page, so they match the program.

> **Nothing is encrypted.** Blood has no encryption that's ready to rely on yet. So the tool only talks to a server on the same machine, unless you say otherwise. See [another machine](#another-machine).

Hemolith isn't finished. The examples use `hemolith/server/stand_in`, a server with no database behind it that answers a few made-up queries, such as `rows 2`. [A real server](../program/README.md) takes the same commands, with real queries in them. That page has how to start one and make its first admin.

## Build it

```sh
blood build --release hemolith/cli -o hemolith-cli
```

## A first request

Put your password in a file that only you can read, and say who you are:

```sh
chmod 600 password.txt
export HEMOLITH_USER=ann HEMOLITH_DATABASE=shop
```

```console
$ hemolith-cli run "select rows 2" --password-file password.txt
 id                                   | name              | cost | placed_on  | status | quantity
--------------------------------------+-------------------+------+------------+--------+----------
 019b7e00-0000-7000-8000-000000000000 | customer number 0 | 0.00 | 2026-01-01 | open   |        0
 019b7e00-0000-7001-8000-00001e3779b2 | customer number 1 | 0.01 | 2026-01-02 | paid   |        1
(2 rows)
```

A request that changes something says how many rows it changed. It can hold several statements with `;` between them. All of them happen, or none do.

```console
$ hemolith-cli run "change 3" --password-file password.txt
3 rows changed.
```

The request can also come from a file with `--file PATH`, or from standard input. That's also the way for one that starts with a `--` comment, which looks like an option otherwise.

```console
$ echo -n "change 1" | hemolith-cli run --password-file password.txt
1 row changed.
```

## Who you are

| Option | Or this variable | What it is |
| --- | --- | --- |
| `--server HOST:PORT` | `HEMOLITH_SERVER` | The server. It's `127.0.0.1:7654` if you leave it out. |
| `--user NAME` | `HEMOLITH_USER` | Your user name |
| `--database NAME` | `HEMOLITH_DATABASE` | The database |
| `--password-file PATH` | | A file with only your password in it. One line ending at the end is ignored. |
| | `HEMOLITH_PASSWORD` | The password itself, if there's no file |

Without a file or a variable, it asks for the password and doesn't show what you type. That needs a terminal.

**The password can't be an option.** Everyone on the machine can see the options of every program, and your shell saves them.

```console
$ hemolith-cli run "select who" --password swordfish
hemolith-cli: A password can't be an option, because everyone on this machine can see it there, and your shell saves it. If you typed a real password, change it. Put yours in a file that only you can read and use --password-file, or set HEMOLITH_PASSWORD, or leave it out and type it when asked. For someone's new password, there's --new-password-file and --choose-password.
```

## Parameters

Never build a request by pasting values into its text. Put `$name` in the text, in single quotes so that your shell leaves it alone, and send the value beside it.

- `--param NAME=VALUE` sends text that takes the type of whatever it meets, so it works for a date, an exact number, an enum's choice or an ID.
- `--param-json NAME=JSON` says the type. [The format](../wire/README.md#values) lists what it can be.

```console
$ hemolith-cli run "select echo" --param city=Perth --param-json count=5 --param-json 'day={"date":"2026-12-31"}' --password-file password.txt
 city  | count | day
-------+-------+------------
 Perth |     5 | 2026-12-31
(1 row)
```

Everyone on the machine can see these values while it runs, so don't send a secret this way.

## Formats

`--format` is `table`, `json` or `csv`.

- **`table`** is for people. A missing value shows as `null`. Its first 500 rows, or 256 KiB of text if that comes first, settle how wide each column is, up to 100. So a longer value can be out of line.
- **`json`** is [the server's own format](../wire/README.md#an-answer), on one line. It ends in `"complete":true` only if the whole answer is there.
- **`csv`** follows RFC 4180, with the names of the columns first. A missing value is an empty field, and empty text is `""`. How many rows changed goes to standard error.

```console
$ hemolith-cli run "select echo" --param empty= --param 'text=a,"b"' --param-json gone=null --format csv --password-file password.txt
empty,text,gone
"","a,""b""",
```

```console
$ hemolith-cli run "change 3" --format json --password-file password.txt
{"changed":3,"complete":true}
```

An answer can be any size, because the rows go out as they come.

**Characters that could control your terminal are never written as they are.** A table shows them as `\n` or `\u001b`, and JSON writes them as `\u001b`. CSV shows them the same way as a table on a terminal, but **leaves them alone in a file or a pipe**, so that the values stay as they were.

`--time-limit SECONDS` is how long the server may work on a request. It's 30 if you leave it out.

## Did it work?

| Exit code | What it means |
| --- | --- |
| 0 | It worked. |
| 1 | The server refused, and nothing changed. |
| 2 | The command is wrong, or what it was given to read is. `run` sent nothing. `shell` may have sent the requests that came before the bad one. |
| 3 | No answer, and nothing changed. It couldn't connect, or an answer to a request that only reads was cut off. |
| 4 | **A write or a change may or may not have happened.** |
| 5 | A write or a change happened, but its answer couldn't be written out, such as to a full disk. Don't run it again. |

What went wrong goes to standard error, with a code that never changes:

```console
$ hemolith-cli run "refuse" --password-file password.txt
hemolith-cli: Refused. Nothing changed. This write is always refused.
Code: refused
```

**If it ends with 1 or 3 after some rows have come out, don't use them.** They aren't the whole answer. A table then has no `(2 rows)` at its end, and JSON has no `"complete":true`. CSV has no such mark, so look at the exit code.

### When nobody knows about a write

It tries again by itself for up to a minute, or for one whole try if `--time-limit` is longer than that. A write still only happens once. If the server is full, it waits longer between tries. If it never hears back, it ends with 4 and gives you the write's ID. **To find out, run the same command again with `--write-id` and that ID**, within a day. It's either done already, or it happens now.

The request has to be exactly the same, down to the last space. If it says `write_id_too_old` or `write_id_reused`, asking again won't help, so look at the data.

**If the message starts with "This write happened.", only its answer is missing.** It still ends with 4. Don't run it again.

**Ctrl-C while a write is on its way ends it at once, with 4 and the write's ID.** It doesn't wait for the server, so the write can still happen after that. Send it again in the same way to find out. If the answer had already come, it says that the write happened, and ends with 5. A program that tells it to end (SIGTERM) gets the same.

Nothing can tell you the ID if the machine stops, or if something kills the tool outright (SIGKILL). If that would matter, make a version 7 UUID yourself, save it, and give it with `--write-id` the first time.

If the system won't let the tool keep watch for Ctrl-C, such as by allowing it no second thread, it sends no write and ends with 3. If you gave it a write's ID, it ends with 4: that write may have happened earlier, and this try didn't find out.

## The shell

`hemolith-cli shell` takes requests one after another. End each one with `;` at the end of a line. It can take several lines, and one request can hold several statements if they share a line.

| On a line of its own | What it does |
| --- | --- |
| `help` | Lists these |
| `again` | Finds out about the last write that may or may not have happened, by sending it again with the same ID |
| `\c` | Forgets the request you're typing |
| `exit`, or Ctrl-D | Leaves |

- The prompt is `shop>` for a new request, `shop->` for more of one, and `shop'>` inside a quote.
- An error doesn't end it.
- **`again` is only about the last unclear write.** It says which one it's sending. If that one can't be asked about, it sends nothing. For an earlier one, use `hemolith-cli run` with `--write-id` and the ID that it showed at the time.
- **It never saves what you type.**
- Ctrl-C ends it. If a write is on its way, it shows a whole command that sends exactly the same write again, with the same ID. The command has your request in it, and it's for bash, zsh or ksh.
- If its input isn't a terminal, it shows no prompts, and ends with the most serious exit code of all its requests. For a script, `run` is better, because it stops where something goes wrong.

## Loading a structure

`--structure` sends a request that changes the structure and has more text than an ordinary one can. It still happens all at once, or not at all.

```sh
hemolith-cli run --structure --file structure.txt --password-file password.txt
```

## Users, roles and databases

| Command | What can come after it |
| --- | --- |
| `hemolith-cli user` | `list`, `add`, `remove`, `password`, `give`, `take`, `allow-handing-out`, `stop-handing-out` |
| `hemolith-cli role` | `list`, `add`, `remove`, `grant`, `revoke` |
| `hemolith-cli database` | `list`, `add`, `remove` |

`--help` after any of them says more, such as `hemolith-cli user give --help`. They don't need `--database`, and they aren't in the shell.

An admin can do all of it. A manager can only look after the users it makes, and hand out the roles that an admin allows it to.

### Example: a program that makes logins

A program can make a login for each app and remove it later. Give it a manager's login, so that it never has to have an admin's. First, an admin makes a role and says what it allows:

```console
$ hemolith-cli role add orders --password-file password.txt
hemolith-cli: Made the role 'orders'. It allows nothing yet.
```

```console
$ hemolith-cli role grant orders --allow read --allow add --in shop --table Order --password-file password.txt
hemolith-cli: The role 'orders' allows that now.
```

Then comes the manager. Its password goes straight into a new file that only you can read:

```console
$ (umask 077 && set -C && hemolith-cli user add keeper --kind manager --password-file password.txt > keeper.txt)
hemolith-cli: Made the manager 'keeper'. The password is on standard output, and it's never shown again.
```

**Always send a new password to a new file.** Your shell empties the file after `>` before the tool starts. So if that file has the old password, it's gone, even if the tool then refuses. `set -C` makes the shell refuse instead. If the tool refuses, an empty file stays behind. Remove it before you try again.

```console
$ hemolith-cli user allow-handing-out keeper orders --password-file password.txt
hemolith-cli: 'keeper' can hand out the role 'orders' now.
```

From then on the program can do the rest by itself:

```console
$ hemolith-cli user add app-7f3a --role orders --user keeper --password-file keeper.txt
MADE_PASSWORD
hemolith-cli: Made the user 'app-7f3a'. The password is on standard output, and it's never shown again.
```

```console
$ hemolith-cli user list --user keeper --password-file keeper.txt
 name     | kind     | roles      | hands_out | made_by
----------+----------+------------+-----------+---------
 app-7f3a | ordinary | ["orders"] | null      | keeper
(1 row)
```

```console
$ hemolith-cli user remove app-7f3a --user keeper --password-file keeper.txt
hemolith-cli: Removed the user 'app-7f3a'.
```

If you remove a manager, everyone it made goes too. The tool names them all.

### New passwords

`user add` and `user password` need a new password. Hemolith makes one, unless you choose it yourself:

- `--choose-password` asks for it twice, and hides what you type.
- `--new-password-file PATH` reads it from a file. It needs 20 characters or more.

**A password that Hemolith made is only ever on standard output, once, and on a line of its own.** No message or error has it. If standard output is closed or goes to `/dev/null`, nothing is sent. If the password can't be written out after that, such as to a full disk, the tool ends with 5 and shows the command that makes another.

**You always choose your own.** If Hemolith made it and the answer got lost, nobody would have the new one, and the old one might not work any more.

```console
$ hemolith-cli user password ann --password-file password.txt
hemolith-cli: Choose your own new password, with --choose-password or --new-password-file PATH. If Hemolith made it and the answer got lost, nobody would have it, and the old one might not work any more.
```

### What a role allows

`role grant` adds to it, and `role revoke` takes away. They have the same options, and you always have to say how far it goes:

| `--allow` | How far | What it allows |
| --- | --- | --- |
| `read`, `add`, `change`, `delete` | `--in DATABASE`, and `--table TABLE` or `--all-tables` | That much in those tables. `change` and `delete` allow reading too. |
| `structure` | `--in DATABASE` | Changing the structure of the database |
| `export` | `--in DATABASE` or `--all-databases` | Exporting it |

`--allow` can be there more than once, or `--table` can, **but not both in one command.** It wouldn't be clear which belong together, so give the tables one at a time then. `structure` and `export` go further than a table, so they need a command of their own.

```console
$ hemolith-cli role revoke orders --allow add --in shop --table Order --password-file password.txt
hemolith-cli: The role 'orders' doesn't allow that any more.
```

```console
$ hemolith-cli role list --password-file password.txt
 role   | allows | reach     | database | table
--------+--------+-----------+----------+-------
 orders | read   | one table | shop     | Order
(1 row)
```

### Databases

```console
$ hemolith-cli database add farm --password-file password.txt
hemolith-cli: Made the database 'farm'.
```

**Removing one can't be undone.** It asks you to type the name again. In a script, `--yes` goes in its place.

```console
$ hemolith-cli database remove farm --yes --password-file password.txt
hemolith-cli: Removed the database 'farm'.
```

### When nobody knows about a change

These changes have no ID, so the tool never sends one again once it may have happened. It ends with 4, and shows the command to run to find out. Mostly that's one of the lists.

- **If nobody else changes the same names, you can run the same command again.** If someone else might, look at the list first.
- **`name_taken` after `user add`:** the user may be yours from the first time. It shows the command that gets you a password that works, unless it's the name you log in with. That user was there before.
- **`user password` for someone else:** run it again. The first request can still arrive after the second one, and then the password you were shown stops working. So log in with it before you hand it out, and if it ever stops working, run the command again.
- **Your own password:** keep both until you know which one works. It shows the steps.

Ctrl-C while a change is on its way ends in the same way. The change can still happen after that. If the tool can't keep watch for Ctrl-C, it sends nothing and ends with 3.

## Another machine

The password and all the data would travel where anyone on the way can read and change them. So connect through something that encrypts, such as an SSH tunnel:

```sh
ssh -N -L 7654:127.0.0.1:7654 the-server
```

On a private network that you trust, `--allow-unprotected` lets it connect directly.
