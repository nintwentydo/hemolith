# A backup, from start to end

Only for the check. The commands that copy are the ones in `docs/server.md`, and `facts.py` compares the two. One of the databases is in another folder, behind a link, as if it was on another disk. The originals are gone before a server starts on the copy.

```sh
cd "$(mktemp -d)" &&
PASSWORD=$(hemolith setup data ann) &&
hemolith create-database data shipping &&
hemolith create-database data archive &&
mkdir other-disk &&
mv data/databases/2 other-disk/archive &&
ln -s "$PWD/other-disk/archive" data/databases/2
```

```sh
hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
ask() { curl -s -u "ann:$PASSWORD" -H 'Content-Type: application/json' -d "{\"database\": \"$1\", \"query\": \"$2\"}" http://127.0.0.1:7654/query; echo; }
ask shipping "create table A (n int); insert into A set n = 1; insert into A set n = 2; insert into A set n = 3"
ask archive "create table B (n int); insert into B set n = 10; insert into B set n = 20"
kill $!
wait $!
```

```text
{"status":"up"}
{"changed":3,"complete":true}
{"changed":2,"complete":true}
```

```sh
cp -aL data copy &&
find copy -exec sync {} + && sync . &&
hemolith databases copy
```

```text
archive
shipping
```

```sh
rm -r data other-disk
hemolith serve copy &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
ask shipping "select count(*) as rows, sum(n) as total from A"
ask archive "select count(*) as rows, sum(n) as total from B"
```

```text
{"status":"up"}
{"columns":[{"name":"rows","type":"int"},{"name":"total","type":"int"}],"rows":[[3,6]],"changed":0,"complete":true}
{"columns":[{"name":"rows","type":"int"},{"name":"total","type":"int"}],"rows":[[2,30]],"changed":0,"complete":true}
```

```sh
kill $!
wait $!
```
