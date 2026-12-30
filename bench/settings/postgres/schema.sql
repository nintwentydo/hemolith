-- Loaded in this order: tables, rows, then keys and indexes, which is faster than keeping indexes up to date.
CREATE TABLE customers (
    id bigint NOT NULL, email text NOT NULL, name text NOT NULL, city text NOT NULL,
    joined bigint NOT NULL, note text NOT NULL);
CREATE TABLE products (
    id bigint NOT NULL, sku text NOT NULL, name text NOT NULL, category text NOT NULL,
    price bigint NOT NULL, stock bigint NOT NULL) WITH (fillfactor = 80);  -- room to change stock in place
CREATE TABLE orders (
    id bigint NOT NULL, customer bigint NOT NULL, placed_at bigint NOT NULL, status text NOT NULL,
    total bigint NOT NULL, note text NOT NULL) WITH (fillfactor = 90);     -- room to change status in place
CREATE TABLE order_lines (
    order_id bigint NOT NULL, line bigint NOT NULL, product bigint NOT NULL,
    quantity bigint NOT NULL, price bigint NOT NULL);
CREATE TABLE people (id bigint NOT NULL, name text NOT NULL, city text NOT NULL, joined bigint NOT NULL);
-- Each friendship is stored twice, once from each side, so one index answers "who are their friends?"
CREATE TABLE friendships (person bigint NOT NULL, friend bigint NOT NULL, since bigint NOT NULL);
CREATE TABLE posts (id bigint NOT NULL, author bigint NOT NULL, created_at bigint NOT NULL, text text NOT NULL);
CREATE TABLE likes (person bigint NOT NULL, post bigint NOT NULL, at bigint NOT NULL);
