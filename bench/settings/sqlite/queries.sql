-- The statements the driver prepares. Each starts with its name.

-- name: order_by_id
SELECT id, customer, placed_at, status, total, note FROM orders WHERE id = ?1;

-- name: customer_by_email
SELECT id, email, name, city, joined, note FROM customers WHERE email = ?1;

-- name: customer_name
SELECT name FROM customers WHERE id = ?1;

-- name: newest_orders
SELECT id, placed_at, status, total FROM orders WHERE customer = ?1 ORDER BY placed_at DESC, id DESC LIMIT 10;

-- name: products_by_category
SELECT category, count(*), sum(stock), min(price), max(price) FROM products GROUP BY category ORDER BY category;

-- name: begin
BEGIN IMMEDIATE;

-- name: begin_read
BEGIN;

-- name: commit
COMMIT;

-- name: rollback
ROLLBACK;

-- name: take_stock
UPDATE products SET stock = stock - ?2 WHERE id = ?1 AND stock >= ?2 RETURNING price;

-- name: insert_order
INSERT INTO orders (id, customer, placed_at, total, status, note) VALUES (?1, ?2, ?3, ?4, ?5, ?6);

-- name: insert_line
INSERT INTO order_lines (order_id, line, product, quantity, price) VALUES (?1, ?2, ?3, ?4, ?5);

-- name: update_order
UPDATE orders SET status = ?2 WHERE id = ?1;

-- name: delete_order
DELETE FROM orders WHERE id = ?1;

-- name: friends
SELECT friend FROM friendships WHERE person = ?1;

-- name: friends_since
SELECT friend FROM friendships WHERE person = ?1 AND since >= ?2;

-- name: newest_posts
SELECT id, created_at FROM posts WHERE author = ?1 ORDER BY created_at DESC, id DESC LIMIT 10;

-- name: post
SELECT p.author, who.name, p.text, (SELECT count(*) FROM likes l WHERE l.post = p.id)
FROM posts p JOIN people who ON who.id = p.author WHERE p.id = ?1;

-- The link questions again, as one statement each, to compare with small queries from the client.

-- name: sql_friends_of_friends
SELECT f2.friend, count(*) AS shared FROM friendships f1 JOIN friendships f2 ON f2.person = f1.friend
WHERE f1.person = ?1 AND f2.friend <> ?1
  AND f2.friend NOT IN (SELECT friend FROM friendships WHERE person = ?1)
GROUP BY f2.friend ORDER BY shared DESC, f2.friend LIMIT 20;

-- name: sql_reachable_3
WITH one AS MATERIALIZED (SELECT friend FROM friendships WHERE person = ?1),
     two AS MATERIALIZED (
        SELECT friend FROM one
        UNION SELECT f.friend FROM one JOIN friendships f ON f.person = one.friend)
SELECT count(*) FROM (
    SELECT friend FROM two
    UNION SELECT f.friend FROM two JOIN friendships f ON f.person = two.friend)
WHERE friend <> ?1;

-- name: sql_friend_feed
SELECT p.id, p.created_at FROM friendships f JOIN posts p ON p.author = f.friend
WHERE f.person = ?1 ORDER BY p.created_at DESC, p.id DESC LIMIT 10;
