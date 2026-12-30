-- Made after the rows are in, which is faster than keeping them up to date.
CREATE UNIQUE INDEX customers_email ON customers (email);
CREATE UNIQUE INDEX products_sku ON products (sku);
CREATE INDEX orders_newest ON orders (customer, placed_at DESC, id DESC);
CREATE INDEX posts_newest ON posts (author, created_at DESC, id DESC);
