<!-- data: shipments -->

# Requests on an example page

Only for the check, like [the queries](queries.md#refusals) beside this. This one has JSON requests, and shell blocks that use the check's own server.

## In JSON

<!-- to: /query -->
```json
{"database": "shipping", "query": "update Shipment set cost = $cost where number = 1", "parameters": {"cost": 650},
 "write_id": "019b7e00-0000-7000-8000-000000000001"}
```

```json
{"changed": 1, "complete": true}
```

The same again gets the same answer, and changes nothing:

<!-- to: /query -->
```json
{"database": "shipping", "query": "update Shipment set cost = $cost where number = 1", "parameters": {"cost": 650},
 "write_id": "019b7e00-0000-7000-8000-000000000001"}
```

```json
{"changed": 1, "complete": true}
```

<!-- to: /query -->
```json
{"database": "shipping", "query": "select id, cost from Shipment where number = 1"}
```

This is the answer, with an ID that's different every time:

```json
{
  "columns": [{"name": "id", "type": "id"}, {"name": "cost", "type": "int"}],
  "rows": [["019b7e00-0000-7000-8000-0000000000aa", 650]],
  "changed": 0,
  "complete": true
}
```

That ID can be used from here on:

```sql
-- $id = "019b7e00-0000-7000-8000-0000000000aa"
select number, id from Shipment where id = $id
```

| number | id |
| --- | --- |
| 1 | 019b7e00-0000-7000-8000-0000000000aa |

## In a shell

<!-- to: /manage -->
```json
{"action": "create_user", "user": "app"}
```

```json
{"password": "PASSWORD", "complete": true}
```

```sh
ask() {
  curl -s -u 'app:PASSWORD' -H 'Content-Type: application/json' -d "$1" http://127.0.0.1:7654/query
}
ask '{"database": "shipping", "query": "select number from Shipment"}'
```

It has no permissions yet, so this is what comes back:

```json
{"error":{"code":"unknown_database","message":"There's no database 'shipping' that this login can use.","settled":false,"maybe_done":false}}
```

## Not run

<!-- not run: it never ends -->
```sh
while true; do sleep 1; done
```
