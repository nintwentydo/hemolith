# Running a server

One program, one folder. Everything the server keeps is in the folder you give it, and one program uses that folder at a time.

> There's no release yet, and a newer version doesn't have to open an older one's files. [An export moves your data to it](#move-to-a-newer-version). It also has [known faults](differences.md#known-faults), so never keep your only copy of anything in Hemolith.

## The commands

| Command | What it does |
| --- | --- |
| `hemolith setup FOLDER NAME` | Makes the folder if there isn't one, and an admin. Shows the password once. See [which disks](#which-disks) will do. |
| `hemolith create-database FOLDER NAME` | Makes an empty database |
| `hemolith remove-database FOLDER NAME` | Removes a database and everything in it, for good |
| `hemolith databases FOLDER` | Lists the databases, one on each line. If one can't be used, it says why and ends with 1 |
| `hemolith serve FOLDER [SETTING=VALUE …]` | Runs the server. It won't start until there's an admin. |

Stop the server before you run any of the others. While it's running, you can make, remove and list databases [over HTTP](users.md#every-action).

The folder's name and any name you give have to be UTF-8, without the character U+FFFD. If a database's name has a line break in it, the list shows that as `\u{a}`.

To stop the server, send it `SIGTERM`, as `kill` does, or press Ctrl+C. It gives the requests that are running 10 seconds to finish. Then it moves what's in the logs into the databases' own files, so that the next start is quicker, closes everything and ends with 0.

**The last line of its log is `Stopped` if all went well.** Otherwise the last line says what went wrong, and the server ends with 1. Nothing comes after it. If the last line is something else, the server hasn't ended yet, it was killed, or whatever takes its log was too slow for the end of it.

- **If you're in a hurry,** send `SIGTERM` a second time. The server gives up on running requests, and doesn't begin to tidy up another database. You lose nothing, and only the next start takes longer.
- **If a long read or a disk holds it up,** it doesn't wait for ever. About 5 seconds after those 10 it ends with 1, and its log says what it was waiting for. If a disk hangs while the databases close, that takes about 20 seconds, and one more for each database. The server can't know then if another disk has failed too, so if anything isn't on ext4 or XFS, its last line says to [copy the whole folder first](#if-a-database-stays-shut). If the log itself goes to a disk that hangs, the server ends with 1 before it has closed its databases, and the next start has more to read back. It's as safe as [a crash](#after-a-crash).
- **If a disk has failed,** and the server couldn't close a database properly, its last line says which one, and it ends with 1. If that isn't on ext4 or XFS, [copy it before you do anything else](#if-a-database-stays-shut). On those two, everything that was answered as saved is safe, but some of the latest changes may only be in that database's log files. Keep all its files together, and don't change or remove any of them until the server has started again. Otherwise the newest changes can be gone [without a word](differences.md#known-faults). You can copy the whole folder.
- **A service manager has to allow for that.** With systemd and up to 20 databases, `TimeoutStopSec=60` is enough. If you've raised `stop_time_ms`, add as much to that.

## Settings

Give them after the folder, as in `hemolith serve data port=8000 cache_mb=256`. There's no settings file.

| Setting | If you leave it out | What it is |
| --- | --- | --- |
| `port` | `7654` | Where it listens |
| `cache_mb` | `64 MB` | Memory for each database's busy pages. See [memory](#memory). |
| `time_limit_ms` | `30 seconds` | How long a request gets if it doesn't say |
| `max_time_limit_ms` | `10 minutes` | The longest a request can ask for |
| `connections` | `200` | Connections at once |
| `running` | `86` | Requests running at once. One database can have three quarters of them, so one whose disk hangs can't stop the others. The rest wait a second for a turn, and then get `too_busy`. |
| `memory_mb` | `128 MB` | The most memory that **one request** can use to work out its answer. It isn't a limit for the whole server. See [memory](#memory). |
| `work` | `1000000000` | The most work that one request can do. Each row, link or index entry it reads counts as one. |
| `rows` | `10000000` | The most rows in one answer |
| `log_mb` | `64 MB` | How big each database's log gets before the server clears it. At most 16384. See [below](#a-bigger-log). |
| `allow_unproven_disk` | none | `1` makes databases on any file system. See [which disks](#which-disks). |
| `host_name` | none | A name that the server can be reached by. You can give it more than once. See [other computers](#other-computers). |
| `unprotected_address` | none | Another address to listen on, in place of `127.0.0.1`. See [other computers](#other-computers). |

These are rarely worth changing: `turn_wait_ms`, `max_head_bytes`, `max_headers`, `max_body_bytes`, `max_structure_body_bytes`, `max_manage_body_bytes`, `max_bodies_bytes`, `max_answers_bytes`, `structures_running`, `max_reading_bytes`, `reading_bytes_per_byte`, `query_reading_bytes`, `structure_reading_bytes`, `small_reading_bytes`, `head_time_ms`, `request_time_ms`, `idle_time_ms`, `first_piece_bytes`, `piece_bytes` and `stop_time_ms`. `hemolith/server/settings.blood` says what each one does.

### A bigger log

**If long loads keep stopping, try `log_mb=256`.** Every change goes to the database's log first. When the log is full, the server moves what's in it to the data file. If changes come in faster than that, they have to wait. A bigger log puts that off, and costs this:

- **Disk space.** The log can take up to four times `log_mb` for each database, and its files never get shorter.
- **Time to start after a crash.** The server goes through the whole log of a database before it can be used.

`hemolith/program/README.md` says what was measured.

## Which disks

**Use ext4 or XFS.** `df -T FOLDER` shows which one a folder is on. On those two we tested what's left after a disk has failed to save something. On any other file system, such as btrfs or ZFS, Hemolith refuses to make a database. If the disk fails to save something there, a database could be lost the next time it's opened.

To go ahead anyway, put `allow_unproven_disk=1` at the end of `hemolith setup`, `create-database`, `load`, `load-users` and `serve`. The server then warns about it each time it starts. A database that's there already opens when the server starts, with the same warning. Keep backups. **On such a disk, one error while something is being written keeps the database shut until you start the server again,** and then [there are steps to follow](#if-a-database-stays-shut). A full disk can do that too.

With Docker, keep the folder in a volume. What's outside one is usually on `overlayfs`, and that's refused too.

### If a database stays shut

**If a disk that isn't ext4 or XFS fails to save something, the server leaves the database shut.** On those two it opens it again by itself. On any other, Linux may say with the next write that it lost an earlier one, or show something that it never saved. So requests to it get `database_unavailable`, and the log says which folder it is. If there are too many for one line, stop the server: its last line names every one. The other databases go on. Then do this, in this order:

1. **Copy the folder that the log names to another disk.** Go to where you want the copy, and run `cp -aL FOLDER COPY && find COPY -exec sync {} + && sync .`. COPY has to be a name that isn't there yet. If any of it fails, don't trust the copy.
2. **Stop your apps, then the server, and read its last line.** Another disk may have failed since. If the line names a folder that you haven't copied, copy that one too. If the server or your apps start by themselves with the computer, turn that off until you've finished.
3. **Restart the computer if you can,** once the copy is finished. Restarting only the server or a container isn't enough.
4. **Start the server, and look at the database before your apps change anything.** Ask it for the last changes that you know of.
5. **If it doesn't open, or something is missing,** stop the server again. Move the folder somewhere else, and put a copy of your copy in its place, on a disk that works. That way, the first copy stays as it is. Then start the server. If that doesn't open either, go back to your last good backup.

**Why in this order:** Linux may still have changes in memory that never got to the disk. The copy saves what's left of those, and restarting the computer takes them away. If you only restart the server, Linux still shows them, and opening the database on top of that is what can lose it. The server can go on running while you copy, because it doesn't touch that folder any more. [A copy of the folder](#a-copy-of-the-folder) says why each part of the command is there.

If the folder is `users`, that's the server's own small database. Logins and queries still work, and changes to users and databases are refused with `not_saved`. The steps are the same.

## Memory

**Each database has a cache of its own, and they don't share.** So 100 databases with the 64 MB they start with can take 6,400 MB for their caches alone. Linux stops a program that takes more memory than there is.

A cache usually takes its memory as it fills, but plan for all of them to be full.

To choose `cache_mb`, take the memory you can spare and leave a good part of it for the requests. Each one can take `memory_mb` for its answer, and nothing counts them together. With 86 at once, that could be 11 GB if they all took the most they can. With `running=64` it would be 8 GB. Each can take more for reading its text and saving its changes: one that changes a lot can take another 256 MB. Checking a very big request before it runs can take hundreds of MB more. Answers over 1 MB that clients read slowly can take another 256 MB between them (`max_answers_bytes`). Divide the rest by the number of databases. With a smaller cache, a database that doesn't fit in it has to read from the disk more often.

If all the caches together could take more than there is, the server says so in its log and goes on working. If `cache_mb` alone is more than that, no database can be opened. A limit counts too, such as a container's, or `MemoryMax` on a systemd service or on a group around it. When the server reaches it, Linux ends the server on the spot. That's like any other [crash](#after-a-crash).

## Open files

Each connection and each database needs a few open files, and Linux limits how many a program can have. The usual limit is too low for 20 databases or more. If there isn't room for them all, the server says how many files it needs, and doesn't start. Raise the limit with `ulimit -n`, or with `LimitNOFILE` in a systemd service. Or allow fewer connections.

## Disk space

A new database takes about 50 MB, even when it's empty. Most of that is two log files and a data file, which start at 16 MB each. They all grow in steps of 16 MB when they need to.

When the disk is full, reading goes on, and a change that needs more room is refused with `disk_full`. (On a disk that isn't ext4 or XFS, the database [may shut](#if-a-database-stays-shut) instead.) If the disk fills up just as a change is being saved, nobody may know whether it was. [The marks in the error](changes.md#what-an-error-tells-you) say so, as always.

Make room on the disk then. A little space is kept back for requests that only delete rows or drop things. So a small one may still work, but a big one can be refused as well.

Deleting rows makes room for new ones in the same database. It doesn't make the files smaller.

**After you drop a big table or index, its room comes back over seconds or minutes, not at once.** So if you drop something because the disk is full, wait a little before you save more. That works on a full disk too, and it goes on by itself after a restart.

## The log

The server writes its log to standard error. This keeps it in a file:

<!-- not run: it would go on for ever -->
```sh
./hemolith serve data 2>> hemolith.log
```

There's a line for each request, with the time, the status, how long it took and who sent it:

<!-- not run: the times are different every time -->
```text
2026-12-31T02:31:22.367Z request=2 status=200 code=ok ms=127.874 rows=0 bytes=29 user="ann"
```

**If a request hangs, it gets a line of its own** about 17 seconds after its time limit, and more while it lasts. The line says which request it is and which part of the server it's in:

<!-- not run: nothing should hang -->
```text
Request 2 to /query is 17 s past its time limit. It has been in Database.run for 47 s.
```

**Something that's only slow can get this line too,** such as making a database on a slow disk. If the lines go on for some minutes, restart the server, because nothing else ends a request that hangs. Please report it too, with that line.

The log never has a password, a value or the text of a query in it. If the log can't be written fast enough, lines are left out, and a line says how many.

`GET /health` says `{"status":"up"}` if every database can be used, as far as the server knows, and `{"status":"partly_up"}` if one can't. Then the log usually says which one, and why. A disk that stops answering while a database is in use doesn't show here. Both answers have the status 200, because starting the server again rarely helps. It needs no login.

## After a crash

**If the disk gave errors, [copy the folder](#a-copy-of-the-folder) to another disk before you start the server again.** Keep your last good copy as well.

Then start the server. It finishes what was saved but not yet tidied up, and then it listens. If that takes a database more than 5 seconds, the server listens without it. Until that one is ready, requests to it get `database_unavailable`, so send them again in a moment.

- **If you got a whole answer with `"complete":true`, the change is still there,** apart from what's in [known faults](differences.md#known-faults) and, if you don't use ext4 or XFS, in [which disks](#which-disks). The server only answers once the change is on the disk. An error [says what it means](changes.md#what-an-error-tells-you).
- A change that wasn't answered happened as a whole, or not at all. If it had a [`write_id`](changes.md#if-you-dont-hear-back), send it again to find out which.

## Backups

**For now, stop the server before you make one.** There are two kinds:

| | [An export](#an-export) | [A copy of the folder](#a-copy-of-the-folder) |
| --- | --- | --- |
| What you get | Plain files that anyone can read. Each database has its own, and so do the users. | Everything, the way Hemolith keeps it |
| Which version can use it | The same one, or a newer one | Only one that uses the same files |
| How to check it | One command compares every row | Start a server on it |
| When to use it | For backups, and to move to a newer version | After a disk error |

To try them, with `hemolith` on your `PATH`, make a folder in your home folder, with a database in it:

```sh
cd "$(mktemp -d -p ~)" &&
PASSWORD=$(hemolith setup data ann) &&
hemolith create-database data shipping
```

### An export

This writes the database to a new folder called `monday`. Then it loads that into a throwaway database and compares every row. The users and roles belong to the whole server, so they go in a file of their own:

```sh
hemolith export data shipping monday &&
hemolith full-check monday &&
hemolith export-users data monday-users.json
```

This makes a second server from them, as you would for a newer version:

```sh
hemolith load new shipping monday &&
hemolith load-users new monday-users.json &&
hemolith databases new
```

```text
shipping
```

- **Export every database.** `hemolith databases data` lists them.
- **If any of the commands fails, don't trust the backup.** It says what's wrong and ends with 1, so a script can tell.
- **Keep the files as private as the server.** They have every row, and a hash of everybody's password.
- **Keep them on another computer or disk, and check them there** with `hemolith quick-check monday`. It reads all of them, and finds any that are missing or damaged.
- **Load every database first, under its old name, and then the users.** Users can't be added to a server that has some already.
- **Don't send a change from before the export to the new server.** It can't tell whether the export has that change. With a [`write_id`](changes.md#if-you-dont-hear-back), it's refused with `write_id_too_old`, so [look first](changes.md#when-you-cant-ask). Without one, it can happen twice.

[Exports](../hemolith/export/README.md) has what's in each file, what each check finds, and how to read an export in Python or Postgres.

### Move to a newer version

A newer version can keep its files in another way. Then it changes nothing in a folder from before that, and says something like "this file is in format 2, and this version of Hemolith reads format 3".

So keep the old program until your data is across:

1. **Stop the server.**
2. **With the old program,** [export](#an-export) every database and the users.
3. **With the new program,** load all of them into a new folder, the databases first.
4. **Start the new program on the new folder.** Everyone has the same password as before.

Keep the old folder until you've seen that everything is there. If you don't have the old program any more, build it again from the version you used.

### A copy of the folder

This copies the folder, waits until the copy is on its disk, and lists what's in it:

```sh
cp -aL data copy &&
find copy -exec sync {} + && sync . &&
hemolith databases copy
```

```text
shipping
```

- **Stop the server first.** The files change while it runs, and a copy made then may be no good.
- **If a database is on another disk, make sure that the disk is there.** Without it, the copy can have an older version of the database, or none.
- **Don't leave out `sync`.** Until both have finished, a power cut can still take the copy. The `.` is the folder that the copy is in, so change it if you copy to somewhere else. If any of the commands fails, don't trust the copy.
- **Read the whole list.** If a database can't be used, the list says why. The command still prints all of it, and then ends with 1, so a script can tell.
- **Use `-L`, as above.** If you've put a database on another disk and left a link to it, `cp -a` alone copies the link and leaves the database out. Both servers would then use the same files.
- **Copy to a name that isn't there yet.** If `copy` is there already, `cp` puts the new one inside it, and you'd be looking at the old one.
- **Copy all of it, and put all of it back.** The list of databases and the users are in `users`, and the rows are in `databases`. An older `users` doesn't know the databases that were made after it.
- **Check the copy by starting a server on it,** on another port. Ask each database for something that you changed just before the copy. `hemolith databases` only shows that the files open.
- Keep your last good copy until you've done that.
- **Keep it as private as the server.** It has every row, and a hash of everybody's password.
- Keep it on another computer or disk. A copy can only be opened by a version that uses the same files.

## Other computers

**The server only listens to programs on its own computer until you say otherwise.** The password goes with every request, and Hemolith doesn't encrypt anything itself. So put something in front that does.

### With Caddy

[Caddy](https://caddyserver.com) takes HTTPS from other computers and passes requests on. This is the whole `Caddyfile`:

<!-- not run: it needs a name and a certificate. It was tried by hand. -->
```text
db.example.com {
    reverse_proxy 127.0.0.1:7654
}
```

Tell Hemolith the name, or it refuses requests that use it:

<!-- not run: it would go on for ever -->
```sh
./hemolith serve data host_name=db.example.com
```

Without that, you get `unknown_host`. The check is there so that a web page can't reach your database through a name that points at your computer.

### On a private network

`unprotected_address=10.0.0.5` makes the server listen on that address. **Passwords and data then travel in the open.** Only do this on a network where you trust every computer, or one that encrypts everything, such as a VPN.

## If something goes wrong with a database

One database in trouble doesn't stop the others.

- **It can't be opened.** Requests to it are refused with `database_unavailable`, and the log says why. If the trouble could pass, such as a full disk, the server tries again after 1, 10 and 60 seconds, then leaves it until the next start. If it can't pass, such as damage or a folder that's missing, it doesn't try again. If the disk failed to save something, it only tries again on ext4 and XFS. Anywhere else, the database [stays shut](#if-a-database-stays-shut).
- **Its disk doesn't answer, and gives no error.** Requests that need it wait until it does, whatever their time limit, and new ones soon get `too_busy`. The other databases go on. If it happens while the server starts, it runs without that database, and opens it once the disk answers.
- **Its disk fails while the server is running.** The server closes the database and opens it again by itself, but only on ext4 and XFS. Anywhere else it [stays shut](#if-a-database-stays-shut). A change that was being saved gets an error with `"maybe_done":true`.
- **Its disk fails just as you make it or remove it.** If the answer has `"maybe_done":true`, nobody knows yet whether it's there. Requests to it are refused until the server has found out. Then it's either there with everything in it, or gone.
