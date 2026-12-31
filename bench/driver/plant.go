package main

// Mistakes made on purpose, to prove that the checks notice them.

import (
	"cmp"
	"context"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync/atomic"
	"time"
)

func plantMistake(ctx context.Context, d DB, name string) (DB, error) {
	if name == "oversell" { // on a crowded disk SQLite only got to 114 orders, and none of the timed ones asked for too much
		shortEvery = 10
	}
	switch name {
	case "wrong-answer", "lost-write", "half-order", "lost-update", "busy-client", "oversell", "slow-start", "swapped-lines":
		return &plantedDB{DB: d, name: name, start: time.Now()}, nil
	case "wrong-tie", "date-left-out", "day-too-early", "wrong-product", "wrong-stock", "no-row":
		return d, breakQueries(ctx, d, name)
	}
	return nil, fmt.Errorf("unknown mistake %q", name)
}

// breakQueries makes a mistake inside the adapter's own queries, the way a person writing them might.
func breakQueries(ctx context.Context, d DB, name string) error {
	if by, ok := d.(*byHandDB); ok { // it asks the same queries
		d = by.hemolithDB
	}
	const lowestFirst, highestFirst = "id ASC", "id DESC"
	if name == "no-row" { // an answer without the row that has to be there
		switch d := d.(type) {
		case *pgDB:
			d.queries["reachable_3"] += " LIMIT 0"
			return nil
		case *neoDB:
			d.queries["reachable_3"] += " LIMIT 0"
			return nil
		case *hemolithDB:
			d.queries["reachable_3"] += " limit 0"
			return nil
		}
	}
	switch d := d.(type) {
	case *pgDB:
		switch name {
		case "wrong-tie":
			return change(d.queries, highestFirst, lowestFirst, "customer_orders", "friend_feed")
		case "date-left-out":
			return d.breakFunction(ctx, "route", ">= since_min", "> since_min")
		case "day-too-early":
			return d.breakFunction(ctx, "route", ">= since_min", ">= since_min - 86400000")
		case "wrong-product":
			return d.breakFunction(ctx, "place_order", "l.line, l.product,", "l.line, 1,")
		case "wrong-stock": // it's taken from another product, and everything still adds up
			return d.breakFunction(ctx, "place_order", "WHERE id = products_wanted[i] AND stock >= quantities[i] RETURNING price",
				"WHERE id = (products_wanted[i] + 1) / 2 AND stock >= quantities[i] RETURNING (SELECT p.price FROM products p WHERE p.id = products_wanted[i])")
		}
	case *neoDB:
		switch name {
		case "wrong-tie":
			return change(d.queries, highestFirst, lowestFirst, "customer_orders", "friend_feed")
		case "date-left-out":
			return change(d.queries, ">= $since", "> $since", "filtered_route")
		case "day-too-early":
			return change(d.queries, ">= $since", ">= $since - 86400000", "filtered_route")
		case "wrong-product": // every line goes to the order's first product
			return change(d.queries, "IN [t[0]] | CREATE", "IN [taken[0][0]] | CREATE", "place_order")
		case "wrong-stock":
			return change(d.queries, "SET p.stock = p.stock - item[2]", "MATCH (other:Product {id: (item[1] + 1) / 2}) SET other.stock = other.stock - item[2]", "place_order")
		}
	case *liteDB:
		switch name {
		case "wrong-tie":
			newerPost = func(a, b post) int { return cmp.Or(cmp.Compare(b.at, a.at), cmp.Compare(a.id, b.id)) }
			return change(d.queries, highestFirst, lowestFirst, "newest_orders", "newest_posts")
		case "date-left-out":
			return change(d.queries, ">= ?2", "> ?2", "friends_since")
		case "day-too-early":
			return change(d.queries, ">= ?2", ">= ?2 - 86400000", "friends_since")
		case "wrong-product":
			return change(d.queries, "?2, ?3, ?4", "?2, 1, ?4", "insert_line")
		case "wrong-stock":
			return change(d.queries, "WHERE id = ?1 AND stock >= ?2 RETURNING price",
				"WHERE id = (?1 + 1) / 2 AND stock >= ?2 RETURNING (SELECT p.price FROM products p WHERE p.id = ?1)", "take_stock")
		}
	case *hemolithDB:
		switch name {
		case "wrong-tie": // in the queries, and with `feed=client` in the step that the driver does
			hemolithNewer = func(a, b FeedItem) int {
				return cmp.Or(cmp.Compare(b.CreatedAt, a.CreatedAt), cmp.Compare(a.Post, b.Post))
			}
			return change(d.queries, "id desc", "id asc", "customer_orders", "friend_feed")
		case "wrong-product": // every line goes to the order's first product
			for items := 2; items <= 5; items++ {
				q := fmt.Sprintf("place_order_%d", items)
				for i := 2; i <= items; i++ {
					if err := change(d.queries, fmt.Sprintf(", product = $p%d,", i), ", product = $p1,", q); err != nil {
						return err
					}
				}
			}
			return nil
		case "wrong-stock": // the order's first product loses what was ordered of the others too
			for items := 2; items <= 5; items++ {
				for i := 2; i <= items; i++ {
					if err := change(d.queries, fmt.Sprintf("where id = $p%d and stock", i), "where id = $p1 and stock", fmt.Sprintf("place_order_%d", items)); err != nil {
						return err
					}
				}
			}
			return nil
		}
	}
	return fmt.Errorf("don't know how to make the mistake %q in this database", name)
}

func change(queries map[string]string, old, new string, names ...string) error {
	for _, n := range names {
		if !strings.Contains(queries[n], old) {
			return fmt.Errorf("%s doesn't contain %q, so there's nothing to break", n, old)
		}
		queries[n] = strings.ReplaceAll(queries[n], old, new)
	}
	return nil
}

// breakFunction replaces one of the functions stored in Postgres with a broken one.
func (d *pgDB) breakFunction(ctx context.Context, name, old, new string) error {
	raw, err := os.ReadFile(filepath.Join(d.cfg.Settings, "postgres", "functions.sql"))
	if err != nil {
		return err
	}
	start := "CREATE FUNCTION " + name + "("
	_, body, ok := strings.Cut(string(raw), start)
	body, _, ended := strings.Cut(body, "END $$;")
	if !ok || !ended || !strings.Contains(body, old) {
		return fmt.Errorf("%s doesn't contain %q, so there's nothing to break", name, old)
	}
	conn, err := d.connect(ctx)
	if err != nil {
		return err
	}
	defer conn.Close(ctx)
	_, err = conn.Exec(ctx, "CREATE OR REPLACE FUNCTION "+name+"("+strings.ReplaceAll(body, old, new)+"END $$")
	return err
}

type plantedDB struct {
	DB
	name  string
	n     atomic.Int64
	start time.Time
}

func (p *plantedDB) Client(ctx context.Context) (Client, error) {
	c, err := p.DB.Client(ctx)
	return &plantedClient{c, p}, err
}

type plantedClient struct {
	Client
	p *plantedDB
}

// now is true once every so many calls, for the mistake it's asked about. It's also true for the 10th call. A slow server may not
// get to the 200th, and then there'd be no mistake to notice.
func (c *plantedClient) now(name string, every int64) bool {
	if c.p.name != name {
		return false
	}
	n := c.p.n.Add(1)
	return n == 10 || n%every == 0
}

func (c *plantedClient) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	if c.p.name == "slow-start" { // extra work that halves every 20 seconds, as a server that's still warming up might do
		for range int(40 * math.Exp2(-time.Since(c.p.start).Seconds()/20)) {
			if _, _, err := c.Client.OrderByID(ctx, id); err != nil {
				return Order{}, false, err
			}
		}
	}
	o, ok, err := c.Client.OrderByID(ctx, id)
	if c.now("wrong-answer", 90) {
		o.Total++
	}
	return o, ok, err
}

func (c *plantedClient) ShortestRoute(ctx context.Context, a, b int64) ([]int64, error) {
	r, err := c.Client.ShortestRoute(ctx, a, b)
	if len(r) > 2 && c.now("wrong-answer", 90) {
		r[1] = r[len(r)-1] // the right length and the right ends, through a step that isn't there
	}
	return r, err
}

func (c *plantedClient) InsertOrder(ctx context.Context, o Order) error {
	if c.now("lost-write", 200) {
		return nil // says it's saved, and never sends it
	}
	return c.Client.InsertOrder(ctx, o)
}

func (c *plantedClient) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	if c.now("lost-update", 200) {
		return true, nil // says it's changed, and never sends it
	}
	return c.Client.UpdateOrder(ctx, id, status)
}

func (c *plantedClient) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	if c.p.name == "half-order" {
		t, ok, err := c.Client.PlaceOrder(ctx, o, items)
		if ok && c.now("half-order", 200) {
			// Loses the lines and keeps the order, with the right total. Only the counts can notice.
			if h, ok := c.Client.(interface {
				loseLines(context.Context, int64) error
			}); ok { // it never lets a deleted order's ID be used again
				return t, ok, h.loseLines(ctx, o.ID)
			}
			if _, err := c.Client.DeleteOrder(ctx, o.ID); err != nil {
				return t, ok, err
			}
			o.Total = t
			return t, ok, c.Client.InsertOrder(ctx, o)
		}
		return t, ok, err
	}
	if c.p.name == "oversell" {
		for i := range items {
			if items[i].Quantity > maxStock {
				smaller := append([]Item(nil), items...)
				smaller[i].Quantity = 1
				return c.Client.PlaceOrder(ctx, o, smaller) // accepts an order it should refuse
			}
		}
	}
	if fine := !slices.ContainsFunc(items, func(i Item) bool { return i.Quantity > maxStock }); fine && len(items) > 1 && c.now("swapped-lines", 200) {
		items = slices.Clone(items)
		slices.Reverse(items) // the right lines, with the wrong numbers
	}
	return c.Client.PlaceOrder(ctx, o, items)
}
