# Start here

This page builds Hemolith, sets it up, and makes a small database of shipments. Then it asks some questions, changes a cost, and stops the server without warning to show that nothing is lost.

Copy each block into a terminal, in order. You need Linux, [Blood](https://blood-lang.org/) 0.0.30, `curl` and Python 3.

> Hemolith is new, and there's no release yet. It has [known faults](differences.md#known-faults), so never keep your only copy of anything in it.

## Build it

From the top folder of the repository:

```sh
TRIAL=$(realpath "$(mktemp -d -p ~)") &&
blood build hemolith.program.main --release -o "$TRIAL/hemolith"
```

`mktemp` makes a new, empty folder for this page in your home folder, so nothing of yours is touched. It isn't in `/tmp`, because that's often in memory, and Hemolith only makes databases on [disks it was tested on](server.md#which-disks): ext4 and XFS.

## Set it up

Make a folder for the data, and the first admin. Hemolith makes the password and shows it once. This keeps it for the rest of the page:

```sh
cd "$TRIAL" &&
PASSWORD=$(./hemolith setup data ann)
```

One server can hold several databases. Make one:

```sh
./hemolith create-database data shipping
```

Start the server, and wait until it answers. It listens on port 7654, and only to programs on this computer.

```sh
./hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
```

```json
{"status":"up"}
```

## Send a request

Every request is JSON over HTTP, with the name of the database and the text of the query. This makes a command called `ask`, which takes a query and sends it:

```sh
ask() {
  python3 -c 'import json, sys; print(json.dumps({"database": "shipping", "query": sys.stdin.read()}))' |
    curl -s -u "ann:$PASSWORD" -H 'Content-Type: application/json' -d @- http://127.0.0.1:7654/query
  echo
}
```

## Make the tables

A warehouse has a name. A shipment goes from one warehouse to another, and has a cost.

```sh
ask <<'END'
create table Warehouse (name text unique);

create table Shipment (
  number int unique,
  origin references Warehouse inverse departures,
  destination references Warehouse inverse arrivals,
  cost int check (cost >= 0),
  from origin to destination
)
END
```

```json
{"changed":0,"complete":true}
```

- `references Warehouse` means that the field points at a warehouse.
- `inverse departures` gives the way back a name, so a warehouse has `departures`.
- `from origin to destination` says that a shipment is also a link, and which way it goes.

`"complete":true` means that the whole request worked. If something goes wrong there's an `error` instead, and it says [whether anything could have changed](changes.md#what-an-error-tells-you). If nothing comes back at all, nobody knows whether a change was made. An app has [a way to find out](changes.md#if-you-dont-hear-back).

## Add some rows

```sh
ask <<'END'
insert into Warehouse set name = 'Sydney';
insert into Warehouse set name = 'Melbourne';
insert into Warehouse set name = 'Brisbane';
insert into Warehouse set name = 'Adelaide'
END
ask <<'END'
insert into Shipment set number = 1, cost = 500,
  origin = one(Warehouse where name = 'Sydney'), destination = one(Warehouse where name = 'Melbourne');
insert into Shipment set number = 3, cost = 700,
  origin = one(Warehouse where name = 'Sydney'), destination = one(Warehouse where name = 'Brisbane');
insert into Shipment set number = 4, cost = 1100,
  origin = one(Warehouse where name = 'Melbourne'), destination = one(Warehouse where name = 'Adelaide');
insert into Shipment set number = 5, cost = 1300,
  origin = one(Warehouse where name = 'Brisbane'), destination = one(Warehouse where name = 'Adelaide')
END
```

```json
{"changed":4,"complete":true}
{"changed":4,"complete":true}
```

`one(…)` finds a single row. If there isn't exactly one, the request is refused, and none of its inserts happen.

## Ask about the rows

What has Sydney sent?

```sh
ask <<'END'
select number, destination.name, cost
from Shipment
where origin.name = 'Sydney'
order by number
END
```

```json
{"columns":[{"name":"number","type":"int"},{"name":"name","type":"text"},{"name":"cost","type":"int"}],"rows":[[1,"Melbourne",500],[3,"Brisbane",700]],"changed":0,"complete":true}
```

A dot follows a reference, so `destination.name` is the name of the warehouse that the shipment went to.

## Ask about the routes

How can something get from Sydney to Adelaide, and what does each way cost?

```sh
ask <<'END'
select list(name from nodes) as places, sum(cost from edges) as cost
from paths(Shipment, 2)
where start.name = 'Sydney' and end.name = 'Adelaide'
order by cost
END
```

```json
{"columns":[{"name":"places","type":"list(text)"},{"name":"cost","type":"int"}],"rows":[[["Sydney","Melbourne","Adelaide"],1600],[["Sydney","Brisbane","Adelaide"],2000]],"changed":0,"complete":true}
```

`paths(Shipment, 2)` gives every route of two shipments. `nodes` are the places on it, and `edges` are the shipments.

## Change a cost, and pull the plug

Shipment 1 is going to cost 1,000. Change it, then kill the server before it can tidy anything up:

```sh
ask <<'END'
update one Shipment set cost = 1000 where number = 1
END
kill -9 $!
wait $!
```

```json
{"changed":1,"complete":true}
```

Start it again, and ask both questions in new words. What did Sydney's shipments cost? What's the cheapest way to Adelaide now?

```sh
./hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
ask <<'END'
select sum(cost) as cost from Shipment where origin.name = 'Sydney'
END
ask <<'END'
select list(name from nodes) as places, sum(cost from edges) as cost
from cheapest(Shipment, cost)
where start.name = 'Sydney' and end.name = 'Adelaide'
END
```

```json
{"status":"up"}
{"columns":[{"name":"cost","type":"int"}],"rows":[[1700]],"changed":0,"complete":true}
{"columns":[{"name":"places","type":"list(text)"},{"name":"cost","type":"int"}],"rows":[[["Sydney","Brisbane","Adelaide"],2000]],"changed":0,"complete":true}
```

**One change, and both answers moved.** The total went from 1,200 to 1,700. The way through Melbourne went from 1,600 to 2,100, so the cheapest way now goes through Brisbane. Nobody had to copy the cost into a graph.

## Stop it

```sh
kill $!
wait $!
```

To remove the example too:

```sh
cd
rm -r -- "$TRIAL"
```

## What next

- [Asking questions](queries.md) has the rest of the language, one piece at a time.
- [Tables and links](tables.md) helps you to plan your own tables.
- [Users and roles](users.md) shows how to give an app its own login, so it doesn't use the admin's.
