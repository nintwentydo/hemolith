-- STRICT makes SQLite enforce column types. WITHOUT ROWID stores a table inside its primary key,
-- which suits narrow tables that are always read by that key.
CREATE TABLE customers (
    id INTEGER PRIMARY KEY, email TEXT NOT NULL, name TEXT NOT NULL, city TEXT NOT NULL,
    joined INTEGER NOT NULL, note TEXT NOT NULL) STRICT;
CREATE TABLE products (
    id INTEGER PRIMARY KEY, sku TEXT NOT NULL, name TEXT NOT NULL, category TEXT NOT NULL,
    price INTEGER NOT NULL, stock INTEGER NOT NULL CHECK (stock >= 0)) STRICT;
CREATE TABLE orders (
    id INTEGER PRIMARY KEY, customer INTEGER NOT NULL REFERENCES customers, placed_at INTEGER NOT NULL,
    status TEXT NOT NULL, total INTEGER NOT NULL, note TEXT NOT NULL) STRICT;
CREATE TABLE order_lines (
    order_id INTEGER NOT NULL REFERENCES orders ON DELETE CASCADE, line INTEGER NOT NULL,
    product INTEGER NOT NULL REFERENCES products, quantity INTEGER NOT NULL CHECK (quantity > 0), price INTEGER NOT NULL,
    PRIMARY KEY (order_id, line)) STRICT, WITHOUT ROWID;
CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT NOT NULL, joined INTEGER NOT NULL) STRICT;
-- Each friendship is stored twice, once from each side.
CREATE TABLE friendships (
    person INTEGER NOT NULL REFERENCES people, friend INTEGER NOT NULL REFERENCES people, since INTEGER NOT NULL,
    PRIMARY KEY (person, friend)) STRICT, WITHOUT ROWID;
CREATE TABLE posts (
    id INTEGER PRIMARY KEY, author INTEGER NOT NULL REFERENCES people, created_at INTEGER NOT NULL, text TEXT NOT NULL) STRICT;
CREATE TABLE likes (
    person INTEGER NOT NULL REFERENCES people, post INTEGER NOT NULL REFERENCES posts, at INTEGER NOT NULL,
    PRIMARY KEY (post, person)) STRICT, WITHOUT ROWID;
