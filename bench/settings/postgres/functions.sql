-- place_order: everything or nothing. Raising an error undoes the whole call.
-- The app sends products in ID order, and the loop locks them in that order, so two orders can't wait for each other
-- in a circle. One UPDATE for all the products is shorter, but it doesn't promise an order, and it did deadlock.
CREATE FUNCTION place_order(
    new_id bigint, new_customer bigint, new_placed_at bigint, new_status text, new_note text,
    products_wanted bigint[], quantities bigint[]) RETURNS bigint
LANGUAGE plpgsql AS $$
DECLARE
    prices bigint[] := '{}';
    one_price bigint;
    order_total bigint := 0;
BEGIN
    FOR i IN 1 .. cardinality(products_wanted) LOOP
        UPDATE products SET stock = stock - quantities[i]
        WHERE id = products_wanted[i] AND stock >= quantities[i] RETURNING price INTO one_price;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'not enough stock' USING ERRCODE = 'HM001';
        END IF;
        prices := prices || one_price;
        order_total := order_total + one_price * quantities[i];
    END LOOP;
    INSERT INTO orders VALUES (new_id, new_customer, new_placed_at, new_status, order_total, new_note);
    INSERT INTO order_lines
        SELECT new_id, l.line, l.product, l.quantity, l.price
        FROM unnest(products_wanted, quantities, prices) WITH ORDINALITY AS l (product, quantity, price, line);
    RETURN order_total;
END $$;

-- route: grows a ring of people around each end, always the smaller ring, until the two meet.
-- Then it walks back through the rings to name the people on the way.
CREATE TYPE ring AS (people bigint[]);

CREATE FUNCTION route(from_person bigint, to_person bigint, since_min bigint) RETURNS bigint[]
LANGUAGE plpgsql STABLE SET plan_cache_mode = force_generic_plan AS $$
DECLARE
    a_rings ring[] := ARRAY[ROW(ARRAY[from_person])::ring];
    b_rings ring[] := ARRAY[ROW(ARRAY[to_person])::ring];
    a_ring bigint[] := ARRAY[from_person];
    b_ring bigint[] := ARRAY[to_person];
    a_last bigint[] := '{}';
    b_last bigint[] := '{}';
    next_ring bigint[];
    meet bigint;
    step bigint;
    result bigint[];
BEGIN
    LOOP
        IF cardinality(a_ring) <= cardinality(b_ring) THEN
            -- A friend of someone in this ring is in the ring before, this ring, or the next one.
            SELECT array_agg(friend) INTO next_ring FROM (
                SELECT f.friend FROM unnest(a_ring) r (p) JOIN friendships f ON f.person = r.p
                WHERE f.since >= since_min
                EXCEPT SELECT unnest(a_ring || a_last)) n;
            IF next_ring IS NULL THEN RETURN NULL; END IF;
            a_last := a_ring; a_ring := next_ring; a_rings := a_rings || ROW(next_ring)::ring;
        ELSE
            SELECT array_agg(friend) INTO next_ring FROM (
                SELECT f.friend FROM unnest(b_ring) r (p) JOIN friendships f ON f.person = r.p
                WHERE f.since >= since_min
                EXCEPT SELECT unnest(b_ring || b_last)) n;
            IF next_ring IS NULL THEN RETURN NULL; END IF;
            b_last := b_ring; b_ring := next_ring; b_rings := b_rings || ROW(next_ring)::ring;
        END IF;
        SELECT p INTO meet FROM (SELECT unnest(a_ring) INTERSECT SELECT unnest(b_ring)) m (p) LIMIT 1;
        EXIT WHEN meet IS NOT NULL;
    END LOOP;
    result := ARRAY[meet];
    step := meet;
    FOR i IN REVERSE cardinality(a_rings) - 1 .. 1 LOOP
        SELECT f.friend INTO step FROM friendships f JOIN unnest(a_rings[i].people) r (p) ON r.p = f.friend
        WHERE f.person = step AND f.since >= since_min LIMIT 1;
        result := step || result;
    END LOOP;
    step := meet;
    FOR i IN REVERSE cardinality(b_rings) - 1 .. 1 LOOP
        SELECT f.friend INTO step FROM friendships f JOIN unnest(b_rings[i].people) r (p) ON r.p = f.friend
        WHERE f.person = step AND f.since >= since_min LIMIT 1;
        result := result || step;
    END LOOP;
    RETURN result;
END $$;
