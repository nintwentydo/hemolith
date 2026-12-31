# The command-line tool

`hemolith-cli` sends requests to a Hemolith server and shows the answers. You can use it by hand, or in a script.

> **Nothing it sends is encrypted.** It only talks to a server on the same computer, unless you say otherwise. See [another computer](#another-computer).

## Build it

The examples on this page use a server of their own. From the top folder of the repository, this builds both programs in a new folder in your home folder:

```sh
TRIAL=$(realpath "$(mktemp -d -p ~)") &&
blood build --release hemolith/cli -o "$TRIAL/hemolith-cli" &&
blood build hemolith.program.main --release -o "$TRIAL/hemolith"
```

This makes a database, and keeps the admin's password in a file that only you can read:

```sh
cd "$TRIAL" &&
(umask 077 && set -C && ./hemolith setup data ann > password.txt) &&
./hemolith create-database data shop
```

Start the server:

```sh
./hemolith serve data &
SERVER=$!
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
```

```json
{"status":"up"}
```

## Send a request

Say who you are and where the server is once, for every command after it:

```sh
export HEMOLITH_SERVER=127.0.0.1:7654 HEMOLITH_USER=ann HEMOLITH_DATABASE=shop
./hemolith-cli run "create table Product (name text unique, price decimal(2), stock int optional)" --password-file password.txt
```

```text
0 rows changed.
```

Put `$name` where a value goes, and send the value beside it. Use single quotes, so that your shell leaves the `$` alone. Never paste a value into the text of a query.

```sh
./hemolith-cli run 'insert into Product set name = $name, price = $price' --param 'name=Tea, green' --param price=4.50 --password-file password.txt
./hemolith-cli run 'select name, price, stock from Product' --password-file password.txt
```

```text
1 row changed.
 name       | price | stock
------------+-------+-------
 Tea, green |  4.50 |  null
(1 row)
```

- **`--param NAME=VALUE`** sends text that takes the type of whatever it meets, as [plain text does over HTTP](http.md#values). `--param-json NAME=JSON` says the type.
- Everyone on the computer can see these values while the command runs. Don't send a secret this way.
- A long request can come from a file with `--file PATH`, or from standard input.
- `--structure` sends commands that change the structure, and allows more text.

## Who you are

| Option | Or this variable | What it is |
| --- | --- | --- |
| `--server HOST:PORT` | `HEMOLITH_SERVER` | The server. It's `127.0.0.1:7654` if you leave it out. |
| `--user NAME` | `HEMOLITH_USER` | Your user name |
| `--database NAME` | `HEMOLITH_DATABASE` | The database |
| `--password-file PATH` | | A file with only your password in it |
| | `HEMOLITH_PASSWORD` | The password itself |

If you give no password, it asks for one in your terminal and doesn't show what you type. If you pipe a request into it, it can't ask, so use the file or the variable. **A password can't be an option,** because everyone on the computer could see it.

## For a script

`--format` is `table`, `json` or `csv`. In CSV, a missing value is an empty field, and empty text is `""`.

```sh
./hemolith-cli run 'select name, price, stock from Product' --format csv --password-file password.txt
```

```text
name,price,stock
"Tea, green",4.50,
```

The exit code says what became of the request. It means the same for `run` and for [users, roles and databases](#users-roles-and-databases):

| Exit code | What it means |
| --- | --- |
| 0 | It worked. |
| 1 | The server or the tool refused, and this try changed nothing. |
| 2 | The command is wrong, and nothing was sent. |
| 3 | There was no whole answer, and nothing changed. |
| 4 | **Nobody knows whether a change happened, or it did and its answer got lost.** Read what it says. |
| 5 | A change happened, but its answer couldn't be written out. Don't run it again, and read what it says. |

```sh
./hemolith-cli run 'select nmae from Product' --password-file password.txt || echo "It ended with $?."
```

```text
It ended with 1.
```

What went wrong goes to standard error, and so does [the error's code](errors.md), if there is one.

**If it ends with anything but 0, don't use the rows that came out.** They aren't the whole answer.

## When nobody knows about a change

This is about `run` and `shell`. Users, roles and databases have [rules of their own](#if-nobody-knows-about-one-of-these).

The tool gives every change that these send a [`write_id`](changes.md#if-you-dont-hear-back), and tries again by itself. It does that for up to a minute, or for one whole try if `--time-limit` is longer. The change still happens only once.

**If it ends with 4, read what it says.** If that's "This write happened", don't send it again. Usually it says to run the same command again with `--write-id` and the ID that it shows:

- Run exactly the same command, with the same input, down to the last space. Do it within a day of the time in the ID. If it had `--write-id` already, run it just as it was.
- You get the first answer, whether the change worked or was refused. If it never happened, it can happen now.
- **Keep to the same server and database.** In another one, or in one that was made again or put back from a copy, the change can happen there too.
- **If it shows an ID and doesn't say to run the command again, that wouldn't help.** Look up [what the code means](changes.md#what-an-error-tells-you), and look at the data.
- **The message can say to use a new ID if the change isn't there. That alone isn't enough to know.** Read [when you can't ask](changes.md#when-you-cant-ask) first.

Ctrl+C while a change is on its way usually ends with 4 as well, and the change can still happen after that. If its answer had come already, it ends with 5.

The tool can't always show you the ID, such as when the computer stops or something kills it. **For a change that matters, make a UUIDv7 yourself, save it, and give it with `--write-id` the first time.**

## Several requests by hand

`./hemolith-cli shell` takes one request after another. End each with `;` at the end of a line. `help` lists what else it knows, and `exit` leaves.

**It goes on after a mistake.** So if something went wrong, don't send the whole session again: the changes before and after that can have happened. `again`, on a line of its own, finds out about the last change that nobody knows about. For a script, use `run`.

It never saves what you type.

## Users, roles and databases

An admin can look after these with the tool too, and a manager can look after the users it makes. [Users and roles](users.md) says what each kind can do.

This makes a role that can read and add products, and a login for an app with that role. The app's password goes into a file that only you can read:

```sh
./hemolith-cli role add clerk --password-file password.txt &&
./hemolith-cli role grant clerk --allow read --allow add --in shop --table Product --password-file password.txt &&
(umask 077 && set -C && ./hemolith-cli user add app --role clerk --password-file password.txt > app-password.txt) &&
./hemolith-cli user list --password-file password.txt
```

```text
 name | kind     | roles     | hands_out | made_by
------+----------+-----------+-----------+---------
 ann  | admin    | []        | null      | null
 app  | ordinary | ["clerk"] | null      | null
(2 rows)
```

Each change also says what it did, on standard error. Now the app can log in:

```sh
./hemolith-cli run 'select name from Product' --user app --password-file app-password.txt
```

```text
 name
------------
 Tea, green
(1 row)
```

These all start with `hemolith-cli`. Leave out `--database`, because they don't have it. Put `--help` after one to see its options.

| To do this | Use this |
| --- | --- |
| See the users, the roles or the databases | `user list`, `role list`, `database list` |
| Make a user | `user add NAME`, with `--role ROLE` for each role it should have. `--kind manager` or `--kind admin` makes one of those. |
| Give somebody a role, or take it away | `user give NAME ROLE`, `user take NAME ROLE` |
| Replace a password | `user password NAME` |
| Remove a user | `user remove NAME` |
| Say which roles a manager can hand out | `user allow-handing-out NAME ROLE`, `user stop-handing-out NAME ROLE` |
| Make or remove a role | `role add NAME`, `role remove NAME` |
| Let a role do something, or stop it | `role grant NAME --allow read --in DATABASE --table TABLE`, `role revoke` with the same options |
| Make or remove a database | `database add NAME`, `database remove NAME` |

`--allow` is `read`, `add`, `change`, `delete`, `structure` or `export`. The first four need `--table TABLE` or `--all-tables`. The last two go in a command of their own, without a table. See [permissions](users.md#permissions).

### New passwords

**Always send a new password to a new file.** Your shell empties the file after `>` before the tool starts. So if that file has the old password, it's gone, even if the tool then refuses. `set -C`, as in the example, makes the shell refuse instead. If the tool refuses, an empty file stays behind. Remove it before you try again.

- **A password that Hemolith makes comes out once, on standard output.** If it can't be written out, the tool ends with 5 and shows the command that makes another.
- To choose one yourself, use `--choose-password` in a terminal, or `--new-password-file PATH`. It needs at least 20 characters.
- **If you're an admin and replace your own password, you have to choose the new one.** Keep both until you know which one works. A manager can't replace its own.

### Before you take something away

Only `database remove` asks first: you type the name again. In a script, `--yes` goes in place of that. There's no undo for any of these:

- `database remove` removes everything in the database.
- `user remove` on a manager also removes every user it made.
- `user stop-handing-out` also takes the role from every user that the manager made.
- `role remove` takes the role from everybody.

**`role revoke` can work and still leave the way open.** The role may allow the same thing for all tables, or through `change` or `delete`, which include reading. Then the tool lists what's left on standard error, and still ends with 0. The user's other roles can allow it too, and the tool doesn't say so.

### If nobody knows about one of these

**These changes have no `write_id`.** The tool only sends one again if it knows that the last try changed nothing. If it doesn't know, it ends with 4. Then the change may have happened, or may still be about to. The tool shows what to run to find out. Mostly that's one of the lists. No list shows a password, or rules out a change that's still on its way.

**Don't just run the same command again.** It goes by the name, so it can undo what somebody else did in between, or remove something new that has the old name. Read [if you don't hear back](users.md#if-you-dont-hear-back) first.

## Stop the server

```sh
kill $SERVER
wait $SERVER
```

To remove the example too:

```sh
cd
rm -r -- "$TRIAL"
```

## Another computer

Passwords and data would travel where anyone on the way can read them. So go through something that encrypts, such as an SSH tunnel:

<!-- not run: it needs another computer -->
```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:7700:127.0.0.1:7654 the-server
```

Leave that running. In another terminal, give the tool `--server 127.0.0.1:7700`.

On a private network that you trust, `--allow-unprotected` connects directly. [With Caddy](server.md#with-caddy) shows how an app can use HTTPS.

`hemolith/cli/README.md` in the repository has every detail.
