# A server of its own

Only for the check. This page's shell blocks start their own server.

```sh
mkdir -p ~/trial && cd ~/trial
blood build hemolith.program.main --release -o ~/trial/hemolith
PASSWORD=$(./hemolith setup data ann)
hemolith create-database data shipping
./hemolith serve data &
curl -s --retry 30 --retry-delay 1 --retry-connrefused http://127.0.0.1:7654/health && echo
```

```json
{"status":"up"}
```

```sh
curl -s -u "ann:$PASSWORD" -H 'Content-Type: application/json' -d '{"database": "shipping", "query": "create table A (n int)"}' http://127.0.0.1:7654/query
```

```json
{"changed":0,"complete":true}
```

```sh
kill $!
wait $!
hemolith databases data
```

```text
shipping
```
