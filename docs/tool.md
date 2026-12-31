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

The exit code of `run` says what became of the request:

| Exit code | What it means |
| --- | --- |
| 0 | It worked. |
| 1 | The server or the tool refused, and this try changed nothing. |
| 2 | The command is wrong, and nothing was sent. |
| 3 | There was no whole answer, and nothing changed. |
| 4 | **A change may or may not have happened.** |
| 5 | A change happened, but its answer couldn't be written out. Don't run it again. |

```sh
./hemolith-cli run 'select nmae from Product' --password-file password.txt || echo "It ended with $?."
```

```text
It ended with 1.
```

What went wrong goes to standard error, and so does [the error's code](errors.md), if there is one.

**If it ends with anything but 0, don't use the rows that came out.** They aren't the whole answer.

## When nobody knows about a change

The tool gives every change a [`write_id`](changes.md#if-you-dont-hear-back), and tries again by itself. It does that for up to a minute, or for one whole try if `--time-limit` is longer. The change still happens only once.

**If it ends with 4, read what it says.** Usually that's to run the same command again with `--write-id` and the ID that it shows:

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
