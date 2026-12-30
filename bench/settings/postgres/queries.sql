-- The statements the driver prepares. Each starts with its name.

-- name: order_by_id
SELECT id, customer, placed_at, status, total, note FROM orders WHERE id = $1;

-- name: customer_by_email
SELECT id, email, name, city, joined, note FROM customers WHERE email = $1;

-- name: customer_orders
SELECT c.name, o.id, o.placed_at, o.status, o.total
FROM customers c LEFT JOIN LATERAL (
    SELECT id, placed_at, status, total FROM orders
    WHERE customer = c.id ORDER BY placed_at DESC, id DESC LIMIT 10) o ON true
WHERE c.id = $1 ORDER BY o.placed_at DESC, o.id DESC;

-- name: products_by_category
SELECT category, count(*), sum(stock)::bigint, min(price), max(price) FROM products GROUP BY category ORDER BY category;

-- name: insert_order
INSERT INTO orders (id, customer, placed_at, status, total, note) VALUES ($1, $2, $3, $4, $5, $6);

-- name: place_order
SELECT place_order($1, $2, $3, $4, $5, $6, $7);

-- The other way to place an order: these statements sent together, with one batch_take_stock for each product.
-- The table's own rule against negative stock raises an error when a product is short.
-- name: batch_take_stock
UPDATE products SET stock = stock - $2 WHERE id = $1;

-- name: batch_order
INSERT INTO orders SELECT $1, $2, $3, $4, sum(p.price * w.quantity), $5
FROM unnest($6::bigint[], $7::bigint[]) AS w (product, quantity) JOIN products p ON p.id = w.product
RETURNING total;

-- name: batch_lines
INSERT INTO order_lines SELECT $1, w.line, w.product, w.quantity, p.price
FROM unnest($2::bigint[], $3::bigint[]) WITH ORDINALITY AS w (product, quantity, line) JOIN products p ON p.id = w.product;

-- name: update_order
UPDATE orders SET status = $2 WHERE id = $1;

-- name: delete_order
DELETE FROM orders WHERE id = $1;

-- name: friends_of_friends
SELECT f2.friend, count(*) FROM friendships f1 JOIN friendships f2 ON f2.person = f1.friend
WHERE f1.person = $1 AND f2.friend <> $1
  AND f2.friend NOT IN (SELECT friend FROM friendships WHERE person = $1)
GROUP BY f2.friend ORDER BY count(*) DESC, f2.friend LIMIT 20;

-- name: reachable_3
WITH one AS MATERIALIZED (SELECT friend FROM friendships WHERE person = $1),
     two AS MATERIALIZED (
        SELECT friend FROM one
        UNION SELECT f.friend FROM one JOIN friendships f ON f.person = one.friend)
SELECT count(DISTINCT friend) FROM (
    SELECT friend FROM two
    UNION ALL SELECT f.friend FROM two JOIN friendships f ON f.person = two.friend) three
WHERE friend <> $1;

-- name: route
SELECT route($1, $2, $3);

-- name: friend_feed
SELECT p.id, p.created_at, p.author, who.name, p.text, (SELECT count(*) FROM likes l WHERE l.post = p.id)
FROM (
    SELECT newest.id FROM friendships f CROSS JOIN LATERAL (
        SELECT id, created_at FROM posts WHERE author = f.friend ORDER BY created_at DESC, id DESC LIMIT 10) newest
    WHERE f.person = $1 ORDER BY newest.created_at DESC, newest.id DESC LIMIT 10) pick
JOIN posts p ON p.id = pick.id JOIN people who ON who.id = p.author
ORDER BY p.created_at DESC, p.id DESC;
