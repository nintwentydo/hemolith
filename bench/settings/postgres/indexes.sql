-- One statement per line. The loader runs four at a time, group by group. A blank line ends a group.
ALTER TABLE customers ADD PRIMARY KEY (id)
ALTER TABLE products ADD PRIMARY KEY (id)
ALTER TABLE orders ADD PRIMARY KEY (id)
ALTER TABLE order_lines ADD PRIMARY KEY (order_id, line)
ALTER TABLE people ADD PRIMARY KEY (id)
ALTER TABLE friendships ADD PRIMARY KEY (person, friend) INCLUDE (since)
ALTER TABLE posts ADD PRIMARY KEY (id)
ALTER TABLE likes ADD PRIMARY KEY (post, person)

ALTER TABLE customers ADD UNIQUE (email)
ALTER TABLE products ADD UNIQUE (sku)
CREATE INDEX orders_newest ON orders (customer, placed_at DESC, id DESC)
CREATE INDEX posts_newest ON posts (author, created_at DESC, id DESC)

ALTER TABLE products ADD CHECK (stock >= 0)
ALTER TABLE orders ADD FOREIGN KEY (customer) REFERENCES customers
ALTER TABLE friendships ADD FOREIGN KEY (person) REFERENCES people
ALTER TABLE posts ADD FOREIGN KEY (author) REFERENCES people

ALTER TABLE order_lines ADD FOREIGN KEY (order_id) REFERENCES orders ON DELETE CASCADE
ALTER TABLE likes ADD FOREIGN KEY (post) REFERENCES posts
ALTER TABLE friendships ADD FOREIGN KEY (friend) REFERENCES people

ALTER TABLE order_lines ADD CHECK (quantity > 0), ADD FOREIGN KEY (product) REFERENCES products
ALTER TABLE likes ADD FOREIGN KEY (person) REFERENCES people

-- These tables are stored in order of the column named here, and Postgres's usual sample of 30,000 rows then sees far too few
-- different values. On the large data it guessed 864 friends for each person instead of 56, and read a whole index for one question.
-- So tell it how many there are. A bigger sample also fixes the guess, but it made planning one join take 260 ms.
DO $$ BEGIN EXECUTE format('ALTER TABLE friendships ALTER COLUMN person SET (n_distinct = %1$s), ALTER COLUMN friend SET (n_distinct = %1$s)', (SELECT count(*) FROM people)); END $$
DO $$ BEGIN EXECUTE format('ALTER TABLE likes ALTER COLUMN post SET (n_distinct = %s)', (SELECT count(*) FROM posts)); END $$
DO $$ BEGIN EXECUTE format('ALTER TABLE order_lines ALTER COLUMN order_id SET (n_distinct = %s)', (SELECT count(*) FROM orders)); END $$

VACUUM (ANALYZE) customers
VACUUM (ANALYZE) products
VACUUM (ANALYZE) orders
VACUUM (ANALYZE) order_lines
VACUUM (ANALYZE) people
VACUUM (ANALYZE) friendships
VACUUM (ANALYZE) posts
VACUUM (ANALYZE) likes
