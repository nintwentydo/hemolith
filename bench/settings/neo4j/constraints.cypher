// Each of these also makes the index that lookups use.
CREATE CONSTRAINT customer_id FOR (n:Customer) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT customer_email FOR (n:Customer) REQUIRE n.email IS UNIQUE;
CREATE CONSTRAINT product_id FOR (n:Product) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT product_sku FOR (n:Product) REQUIRE n.sku IS UNIQUE;
CREATE CONSTRAINT order_id FOR (n:Order) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT person_id FOR (n:Person) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT post_id FOR (n:Post) REQUIRE n.id IS UNIQUE;
