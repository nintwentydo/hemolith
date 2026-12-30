// The queries the driver sends. Each starts with its name.
// A relationship type here only ever joins one kind of node to another, so most far ends need no label, which saves a check.

// name: order_by_id
MATCH (o:Order {id: $id})<-[:PLACED]-(c)
RETURN o.id, c.id, o.placed_at, o.status, o.total, o.note

// name: customer_by_email
MATCH (c:Customer {email: $email}) RETURN c.id, c.email, c.name, c.city, c.joined, c.note

// name: customer_orders
MATCH (c:Customer {id: $id}) OPTIONAL MATCH (c)-[:PLACED]->(o)
RETURN c.name, o.id AS id, o.placed_at AS at, o.status, o.total ORDER BY at DESC, id DESC LIMIT 10

// name: products_by_category
MATCH (p:Product) RETURN p.category AS category, count(*), sum(p.stock), min(p.price), max(p.price) ORDER BY category

// name: insert_order
MATCH (c:Customer {id: $customer})
CREATE (c)-[:PLACED]->(o:Order {id: $id, placed_at: $placed_at, status: $status, total: $total, note: $note})
RETURN 1

// Taking stock locks each product until the end. If any is short or doesn't exist, the stock goes back in the same transaction,
// so nobody sees it move. OPTIONAL keeps a row for a product that doesn't exist. Without it, that line would be dropped without a word.
// name: place_order
MATCH (c:Customer {id: $customer})
UNWIND $items AS item
OPTIONAL MATCH (p:Product {id: item[1]})
SET p.stock = p.stock - item[2]
WITH c, collect([p, item[0], item[2], p.price]) AS taken, min(p.stock) >= 0 AND count(p) = size($items) AS fine, sum(p.price * item[2]) AS total
CALL (c, taken, fine, total) {
  WITH c, taken, fine, total WHERE fine
  CREATE (c)-[:PLACED]->(o:Order {id: $id, placed_at: $placed_at, status: $status, total: total, note: $note})
  FOREACH (t IN taken | FOREACH (p IN [t[0]] | CREATE (o)-[:CONTAINS {line: t[1], quantity: t[2], price: t[3]}]->(p)))
  RETURN true AS ok
  UNION
  WITH c, taken, fine, total WHERE NOT fine
  FOREACH (t IN taken | FOREACH (p IN [t[0]] | SET p.stock = p.stock + t[2]))
  RETURN false AS ok
}
RETURN ok, total

// name: update_order
MATCH (o:Order {id: $id}) SET o.status = $status RETURN 1

// name: delete_order
MATCH (o:Order {id: $id}) DETACH DELETE o RETURN 1

// name: friends_of_friends
MATCH (me:Person {id: $id})-[:FRIEND]-(f)
WITH me, collect(f) AS mine
CALL (me, mine) {
  UNWIND mine AS f
  MATCH (f)-[:FRIEND]-(other) WHERE other <> me
  RETURN other, count(*) AS shared
}
WITH mine, other, shared WHERE NOT other IN mine
RETURN other.id AS id, shared ORDER BY shared DESC, id LIMIT 20

// name: reachable_3
MATCH (me:Person {id: $id})-[:FRIEND*1..3]-(other:Person) WHERE other <> me RETURN count(DISTINCT other)

// name: shortest_route
MATCH p = SHORTEST 1 (a:Person {id: $from})-[:FRIEND]-+(b:Person {id: $to}) RETURN [n IN nodes(p) | n.id]

// name: filtered_route
MATCH p = SHORTEST 1 (a:Person {id: $from})-[r:FRIEND WHERE r.since >= $since]-+(b:Person {id: $to}) RETURN [n IN nodes(p) | n.id]

// name: friend_feed
MATCH (:Person {id: $id})-[:FRIEND]-(f)-[:WROTE]->(p)
WITH f, p, p.created_at AS at, p.id AS id ORDER BY at DESC, id DESC LIMIT 10
RETURN id, at, f.id, f.name, p.text, COUNT { (p)<-[:LIKES]-() } ORDER BY at DESC, id DESC