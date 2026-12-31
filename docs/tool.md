# The command-line tool

`hemolith-cli` sends requests to a Hemolith server and shows the answers. You can use it by hand, or in a script.

> **Nothing it sends is encrypted.** It only talks to a server on the same computer, unless you say otherwise. See [another computer](#another-computer).

## Build it

From the top folder of the repository:

```sh
TRIAL=$(realpath "$(mktemp -d)") &&
blood build --release hemolith/cli -o "$TRIAL/hemolith-cli"
```

The examples on this page use a server of their own, in the same new folder. This starts it, and keeps the admin's password in a file that only you can read:

```sh
cd "$TRIAL" &&
umask 077 &&
hemolith setup data ann > password.txt &&
hemolith create-database data shop
hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
```

```json
{"status":"up"}
```

## Send a request

Say who you are once, for every command after it:

```sh
export HEMOLITH_USER=ann HEMOLITH_DATABASE=shop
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

If you give no password, it asks for one and doesn't show what you type. **A password can't be an option,** because everyone on the computer could see it.

## For a script

`--format` is `table`, `json` or `csv`. In CSV, a missing value is an empty field, and empty text is `""`.

```sh
./hemolith-cli run 'select name, price, stock from Product' --format csv --password-file password.txt
```

```text
name,price,stock
"Tea, green",4.50,
```

The exit code says what became of the request:

| Exit code | What it means |
| --- | --- |
| 0 | It worked. |
| 1 | The server refused, and this try changed nothing. |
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

What went wrong goes to standard error, and so does [the error's code](errors.md).

**If it ends with anything but 0, don't use the rows that came out.** They aren't the whole answer.

## When nobody knows about a change

The tool gives every change a [`write_id`](changes.md#if-you-dont-hear-back), and tries again by itself for up to a minute. The change still happens only once. If it never hears back, it ends with 4 and shows the ID.

**To find out, run the same command again with `--write-id` and that ID, within a day.** Either it's done already, or it happens now. The request has to be exactly the same, down to the last space.

Ctrl+C while a change is on its way ends with 4 as well. The change can still happen after that.

If the computer stops, or something kills the tool, nobody can tell you the ID. If that would matter, make a UUIDv7 yourself, save it, and give it with `--write-id` the first time.

## Several requests by hand

`./hemolith-cli shell` takes one request after another. End each with `;` at the end of a line. `help` lists what else it knows, and `exit` leaves.

It never saves what you type. For a script, `run` is better, because it stops where something goes wrong.

## Another computer

Passwords and data would travel where anyone on the way can read them. So go through something that encrypts, such as an SSH tunnel:

<!-- not run: it needs another computer -->
```sh
ssh -N -L 7654:127.0.0.1:7654 the-server
```

On a private network that you trust, `--allow-unprotected` connects directly. [With Caddy](server.md#with-caddy) shows how an app can use HTTPS.

`hemolith/cli/README.md` in the repository has every detail.
