# Running Hemolith

This makes a small database of shipments, asks it some questions, and shows that it's all still there after the server is killed. Copy each block into a terminal, in order. You need Blood and `curl`.

> Hemolith isn't finished. The way it keeps data on the disk can still change, so don't keep anything in it that you can't lose.

`checks/readme.py` runs all of this and compares every answer, so it matches the code.

## Start it

From the top folder of this repository, build the server:

```sh
mkdir -p ~/hemolith-trial
blood build hemolith.program.main --release -o ~/hemolith-trial/hemolith
```

Make an admin and a database. The password is shown once, so this keeps it for the rest of the example:

```sh
cd ~/hemolith-trial
PASSWORD=$(./hemolith setup data ann)
./hemolith create-database data shipping
```

Start the server, and wait until it's up. It listens on port 7654, and only to this computer:

```sh
./hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
```

```json
{"status":"up"}
```

This saves some typing. It sends whatever you give it as a request:

```sh
ask() {
  curl -s -u "ann:$PASSWORD" -H 'Content-Type: application/json' -d @- http://127.0.0.1:7654/query
  echo
}
```

## Make the tables

A shipment goes from one warehouse to another. It's a row with a cost, and also a link you can follow between the two. `curl` leaves out the line breaks, so start each new line of a query with a space.

```sh
ask <<'END'
{"database": "shipping", "query": "
  create table Warehouse (name text unique);
  create table Inspector (name text unique);
  create table Shipment (
    number int unique,
    origin references Warehouse inverse departures,
    destination references Warehouse inverse arrivals,
    cost int check (cost >= 0),
    from origin to destination
  );
  create table Inspection (
    number int unique,
    inspector references Inspector inverse inspections,
    shipment references Shipment inverse inspections,
    from inspector to shipment
  )"}
END
```

```json
{"changed":0,"complete":true}
```

## Add some rows

Everything in one request happens together, or not at all.

```sh
ask <<'END'
{"database": "shipping", "query": "
  insert into Warehouse set name = 'A';
  insert into Warehouse set name = 'B';
  insert into Warehouse set name = 'C';
  insert into Warehouse set name = 'D';
  insert into Inspector set name = 'Lin';
  insert into Inspector set name = 'Mo'"}
END
ask <<'END'
{"database": "shipping", "query": "
  insert into Shipment set number = 1, cost = 500,
    origin = one(Warehouse where name = 'A'), destination = one(Warehouse where name = 'B');
  insert into Shipment set number = 2, cost = 500,
    origin = one(Warehouse where name = 'A'), destination = one(Warehouse where name = 'B');
  insert into Shipment set number = 3, cost = 700,
    origin = one(Warehouse where name = 'A'), destination = one(Warehouse where name = 'C');
  insert into Shipment set number = 4, cost = 1100,
    origin = one(Warehouse where name = 'B'), destination = one(Warehouse where name = 'D');
  insert into Shipment set number = 5, cost = 1300,
    origin = one(Warehouse where name = 'C'), destination = one(Warehouse where name = 'D');
  insert into Inspection set number = 10,
    inspector = one(Inspector where name = 'Lin'), shipment = one(Shipment where number = 1);
  insert into Inspection set number = 11,
    inspector = one(Inspector where name = 'Mo'), shipment = one(Shipment where number = 1)"}
END
```

```json
{"changed":6,"complete":true}
{"changed":7,"complete":true}
```

## Ask about them

What left A, where did it go, and how often was it inspected?

```sh
ask <<'END'
{"database": "shipping", "query": "
  select number, destination.name, cost, count(inspections) as checks
  from Shipment
  where origin.name = $from
  order by number",
 "parameters": {"from": "A"}}
END
```

```json
{"columns":[{"name":"number","type":"int"},{"name":"name","type":"text"},{"name":"cost","type":"int"},{"name":"checks","type":"int"}],"rows":[[1,"B",500,2],[2,"B",500,0],[3,"C",700,0]],"changed":0,"complete":true}
```

Which two shipments get something from A to D, and what does each way cost?

```sh
ask <<'END'
{"database": "shipping", "query": "
  select list(number from edges) as shipments, sum(cost from edges) as cost
  from paths(Shipment, 2)
  where start.name = 'A' and end.name = 'D'
  order by first.number"}
END
```

```json
{"columns":[{"name":"shipments","type":"list(int)"},{"name":"cost","type":"int"}],"rows":[[[1,4],1600],[[2,4],1600],[[3,5],2000]],"changed":0,"complete":true}
```

## Pull the plug

Change a cost, then kill the server without letting it finish anything:

```sh
ask <<'END'
{"database": "shipping", "query": "update Shipment set cost = 800 where number = 1"}
END
kill -9 $!
wait $!
```

```json
{"changed":1,"complete":true}
```

Start it again. The new cost is there, and so is the way through shipment 1 that costs more because of it:

```sh
./hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
ask <<'END'
{"database": "shipping", "query": "
  select list(number from edges) as shipments, sum(cost from edges) as cost
  from paths(Shipment, 2)
  where start.name = 'A' and end.name = 'D'
  order by first.number"}
END
```

```json
{"status":"up"}
{"columns":[{"name":"shipments","type":"list(int)"},{"name":"cost","type":"int"}],"rows":[[[1,4],1900],[[2,4],1600],[[3,5],2000]],"changed":0,"complete":true}
```

## Keep a copy

An export is the whole database as plain files that anyone can read. Stop the server, write one, and check that it gives back every row. The users have a file of their own.

```sh
kill $!
wait $!
./hemolith export data shipping monday
./hemolith full-check monday
./hemolith export-users data monday-users.json
```

Now make a second server from it, as you would on a new computer or for a new version:

```sh
./hemolith load copy shipping monday
./hemolith load-users copy monday-users.json
./hemolith serve copy &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
ask <<'END'
{"database": "shipping", "query": "select number, cost, destination.name from Shipment order by number limit 2"}
END
```

```json
{"status":"up"}
{"columns":[{"name":"number","type":"int"},{"name":"cost","type":"int"},{"name":"name","type":"text"}],"rows":[[1,800,"B"],[2,500,"B"]],"changed":0,"complete":true}
```

Ann's password still works, and so would everyone else's. [Exports](../export/README.md) has the form of the files, what each check finds, and how to read them in Python or Postgres.

Stop it properly, and remove the example:

```sh
kill $!
wait $!
cd ..
rm -r ~/hemolith-trial
```

## The commands

| Command | What it does |
| --- | --- |
| `hemolith setup FOLDER NAME` | Makes the folder, if there isn't one, and an admin. Shows the password once. |
| `hemolith create-database FOLDER NAME` | Makes an empty database |
| `hemolith remove-database FOLDER NAME` | Removes a database and everything in it, for good |
| `hemolith databases FOLDER` | Lists the databases. If one can't be used, it says why and ends with 1 |
| `hemolith check FOLDER [NAME]` | Looks for damage in the files of every database, or of one |
| `hemolith export FOLDER NAME EXPORT` | Writes a whole database to a new folder called `EXPORT`, and checks the files |
| `hemolith quick-check EXPORT` | Looks for damage in an export, or in a file of users |
| `hemolith full-check EXPORT [WORK]` | Loads an export into a throwaway database and compares every row. That goes in `WORK`, or beside the export, and is removed. |
| `hemolith load FOLDER NAME EXPORT` | Makes a new database from an export, and the folder if there isn't one |
| `hemolith export-users FOLDER FILE` | Writes every user, role, permission and password hash to a new file |
| `hemolith load-users FOLDER FILE` | Puts them in a server that has none |
| `hemolith serve FOLDER [SETTING=VALUE …]` | Runs the server. It won't start until there's an admin. |

Everything in the folder can only be read by the user who ran `setup`. One program uses a folder at a time, so stop the server before you run any of the others. A second one is refused.

**The folder has to be on ext4 or XFS.** Anywhere else, `setup`, `create-database`, `load` and `load-users` refuse, because nobody has tested what's left there after a disk has failed to save something. `allow_unproven_disk=1` at the end of any of them makes it go ahead. `serve` takes it too, for databases that are made over HTTP. It then warns about the disk each time it starts.

`settings.blood` has every setting. The ones you're most likely to want:

| Setting | If you leave it out | What it is |
| --- | --- | --- |
| `port` | `7654` | Where it listens |
| `cache_mb` | `64` | Memory for each database's busy pages, in MB. See below if you have many databases. |
| `log_mb` | `64` | How big each database's log gets before the server clears it, in MB. See below before you raise it. |
| `time_limit_ms` | `30000` | How long a request gets if it doesn't say |

[hemolith/wire/README.md](../wire/README.md) has everything about requests and answers.

**With many databases, lower `cache_mb`.** Every database gets a cache of its own, and they don't share. So 100 databases with the default 64 can take 6,400 MB for their caches alone, and Linux stops a program that takes more memory than there is.

To choose a number, take the memory you can spare, leave a good part of it for the requests, and divide the rest by the number of databases. With a smaller cache, a database that's bigger than it has to read from the disk more often.

**More requests at once can take more memory.** One can hold up to 128 MB for its answer (`memory_mb`), also while somebody reads that slowly, and nothing counts them together. So the 86 that run at once (`running`) could take 11 GB if every one of them needed the most it may. With `running=64` that would be 8 GB. A short question takes less than 1 MB.

If the caches of all the databases could take more than the computer or the container has, the server warns about it in its log, with both figures. It does that when it starts and when a database is made, and it goes on working.

**If long loads keep stopping, try `log_mb=256`.** Every change goes to the log first. When the log is full, the server moves what's in it to the data file. If changes come in faster than that, they have to wait, and that can take minutes on a busy disk.

A higher `log_mb` puts that off. In one long load here, with `cache_mb=2048`, 1024 took in three times as many rows as 64 did in the same time, and 256 did as well as 4096. More didn't help, because the changed pages have to fit in the cache too, and that was full first. It costs this:

- **Time to start.** After a crash, the server goes through the whole log of a database before it can be used. With small rows, each 100 MB took about 15 seconds of processor time here, and with large texts less than half a second. The log can get to twice `log_mb` when it's busy. A normal stop clears it, but reading it to the end still takes a while.
- **Disk space.** Each database has two log files, and each can grow to twice `log_mb`. They never get shorter, not even with a lower `log_mb` later. If the disk is too small for them, the server clears the log when the disk is full and goes on.

It doesn't take more memory. You can change it at every start, up or down, and the most is 16384.

**With 20 databases or more, let the server open more files.** Each database keeps 4 files open, and each connection up to 3. Many systems stop a program at 1,024 open files. The server works out what it could need, and if that's too much, it says so and doesn't start. This raises the limit for whatever you start in the same terminal:

```text
ulimit -n 65536
```

## Stopping the server

`SIGTERM` or Ctrl-C stops it. It lets running requests finish for up to 10 seconds (`stop_time_ms`), closes every database and ends with 0. Only then does the log say `Stopped`, and that's always its last line. If something went wrong, the last line says what, and it ends with 1.

Before it closes them, it also moves what's in each database's log into its data file, so that the next start has less to do. It doesn't begin another one after 10 seconds. If you're in a hurry, send a second `SIGTERM`: the server gives up on running requests, and doesn't begin to clear another log. You lose nothing either way, and the next start only takes longer.

If a disk doesn't answer, it doesn't wait for ever. The log says what the server is still waiting for, and then it ends with 1. That's about 5 seconds after the requests' time is up. If the disk hangs while the databases close, it's about 20 seconds, and one more for each database. A query that's in the middle of a long calculation can be cut off like this too, and so can very slow upkeep.

If a disk has failed and a database couldn't be closed properly, the last line says which one, and the server ends with 1. Everything that was answered as saved is safe, but some of the latest changes may only be in that database's log files. **Keep all its files together, and don't change or remove any of them until the next start has read them.** If the log lost its end before that, nothing would notice that the newest changes are gone. The other commands say it too if it happens to them, but they end as they would have anyway.

It's as safe as a crash: everything that was answered as saved is saved. A change that got no answer may be saved or not. Sending a write again is safe if it has the same write ID. For anything else, look first.

A service manager has to allow for all that. With systemd and up to 20 databases, `TimeoutStopSec=60` is enough. Add whatever you add to `stop_time_ms`. If Linux itself is waiting for the disk, the program can stay around until the disk answers, and not even `kill -9` ends it.

## If something goes wrong with a database

One database in trouble doesn't stop the others.

- **It can't be opened.** Requests to it are refused with `database_unavailable`, and the server's log says why. If the trouble could pass, such as a full disk, the server tries again after 1, 10 and 60 seconds, then leaves it until the next start. If it can't pass, such as damage or files from another database, it doesn't try again. Nor does it once something couldn't be saved on a disk that isn't ext4 or XFS.
- **Its disk fails while it's running.** The server closes it and opens it again by itself. On anything but ext4 or XFS it stays shut, and the log says [what to do](../../docs/server.md#if-a-database-stays-shut). A write that was cut off gets an error with `"maybe_done": true`. Send it again with the same write ID to find out what happened. It won't happen twice.
- **Its disk doesn't answer at all.** Linux can't tell a disk to give up, so a request that waits for it waits as long as the disk does, whatever its time limit. Those requests can hold 65 of the 86 places that requests run in, so the other databases carry on, as long as there are connections left for them. New requests to that database soon get `too_busy`. If the server starts while the disk of a database is like that, it waits 5 seconds for it, then runs without that database. Requests to it are refused with `database_unavailable`, and the log says that it's still being opened. Once the disk answers, the database opens by itself. If four or more databases are on that disk, a healthy one can take 10 seconds or more to open. If eight or more are, the healthy ones may have to wait until it answers.

The users, the roles and the list of databases are in a small database of their own. If its disk fails, logins and queries carry on, and changes to users and databases are refused with `not_saved` until it works again. The server can't start without it. If that disk doesn't answer at the start, or one that has a folder above the server's, the server waits for it and says nothing.

If that disk fails just as you remove a database, the answer has `"maybe_done": true`, because nobody knows whether the removal was saved. Nobody can use that database until the server has found out. Then it's either there with everything in it, or gone.

**If the disk keeps failing,** trying again does no harm on ext4 or XFS, however often a database fails to open. On any other file system it can lose the database, so there the server doesn't try. Somebody has to [copy the files first](../../docs/server.md#if-a-database-stays-shut), and then start it again. Once the disk works, the database opens with everything that was saved. If the server says that the start of the data file or the log is damaged, opening it could mean losing something without anyone knowing. That can also come from a place that the disk can't read just now, so start the server again before you restore a backup.

**If you put back a copy of the folder,** put back all of it: `users` and `databases` together, both from the same time. The list of databases is in `users`, so an older `users` doesn't know the databases that were made after it. Then:

- Each time the server starts, it names the folders in `databases` that aren't on its list. After 20 of them, it only says how many more there are. If a slow disk keeps it from looking, it says that instead. It never uses one, deletes one or gives its number to a new database.
- A database whose folder, `data`, `log0` or `log1` is from another one isn't opened. The log says which. Every file has its database's ID in it, unless it's empty. **But if the server was killed, and you put back an older copy of only `log0` and `log1`,** the last changes can be gone and nothing says so. So always copy all of a folder, and empty the place where it goes first.
- To get a database back that isn't on the list, stop the server and put back the `users` that goes with it. If its files are mixed up, put back a whole copy of the folder, `users` and `databases` together.

**Removing a database only deletes files that the server made.** Whatever else is in its folder stays, and so does the folder. The log says what's left and where, and you can delete it yourself. If too much happens at once, it says how many things it left out. That's also what happens if:

- you moved something to another disk and left a link, and it was the database, part of it, all of `databases` or `users`, or a file in `users`. A copy of the server can have the same link, and still need the files.
- the `data` file in there isn't this database's, such as one that you copied there from another. Then nothing in the folder goes, because the log files beside it could belong with it.
- a log file is damaged at its start, so it doesn't look like the server's any more.
- the disk can't read the start of a file. The server tries again at each start, and its log says so each time. Once you're sure that you don't need the database, delete its folder yourself.

**Never give two servers the same files.** If you attach one disk or folder to both, the server can't tell, and removing a database from one takes it from the other too.
