package main

// noop answers from memory, inside the client. It isn't a database. It shows the fastest the harness itself can go.
// answerBook is shared with the HTTP stub.

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync/atomic"
)

func init() {
	register(Spec{
		Name: "noop", Label: "Harness only (not a database)",
		Isolation: "none", Notes: []string{"Answers come from the client's own memory. Nothing is saved."},
	}, func(ctx context.Context, c Config) (DB, error) {
		b, err := newAnswerBook(c.PoolDir)
		if err != nil {
			return nil, err
		}
		return noopDB{b}, nil
	})
}

type answerBook struct {
	orders     map[int64]Order
	customers  map[string]Customer
	custOrders map[int64]CustomerOrders
	categories []Category
	suggest    map[int64][]Suggestion
	reach      map[int64]int64
	route      map[[3]int64]int64 // steps. A missing route isn't in the map
	feed       map[int64][]FeedItem
	prices     []int64
	writes     atomic.Int64
}

func newAnswerBook(dir string) (*answerBook, error) {
	p, err := loadPool(dir)
	if err != nil {
		return nil, err
	}
	orders, err1 := readPool(dir, "order_by_id", parseOrder)
	customers, err2 := readPool(dir, "customer_by_email", parseCustomer)
	custOrders, err3 := readPool(dir, "customer_orders", parseCustomerOrders)
	if err := errors.Join(err1, err2, err3); err != nil {
		return nil, err
	}
	b := &answerBook{
		orders: map[int64]Order{}, customers: map[string]Customer{}, custOrders: map[int64]CustomerOrders{},
		categories: p.Categories[0].Answer, suggest: map[int64][]Suggestion{}, reach: map[int64]int64{},
		route: map[[3]int64]int64{}, feed: map[int64][]FeedItem{},
	}
	for _, r := range orders {
		if r.Found {
			b.orders[r.N1] = r.Answer
		}
	}
	for _, r := range customers {
		if r.Found {
			b.customers[r.S] = r.Answer
		}
	}
	for _, r := range custOrders {
		if r.Found {
			b.custOrders[r.N1] = r.Answer
		}
	}
	for _, r := range p.Suggest {
		b.suggest[r.N1] = r.Answer
	}
	for _, r := range p.Reach {
		b.reach[r.N1] = r.Answer
	}
	for _, r := range append(p.Route, p.Filtered...) {
		if r.Found {
			b.route[[3]int64{r.N1, r.N2, r.N3}] = r.Answer
		}
	}
	for _, r := range p.Feed {
		b.feed[r.N1] = r.Answer
	}
	b.prices, err = readPrices(filepath.Join(dir, "prices.txt"))
	return b, err
}

// readPrices reads one price per line. Line 1 is product 1.
func readPrices(path string) ([]int64, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	out := []int64{0}
	for _, s := range strings.Fields(string(raw)) {
		v, err := strconv.ParseInt(s, 10, 64)
		if err != nil {
			return nil, err
		}
		out = append(out, v)
	}
	return out, nil
}

func (b *answerBook) routeFor(from, to, since int64) []int64 {
	steps, ok := b.route[[3]int64{from, to, since}]
	if !ok {
		return nil
	}
	out := make([]int64, steps+1) // the right size and the right ends, but made-up people between
	out[0], out[steps] = from, to
	return out
}

func (b *answerBook) place(items []Item) (int64, bool) {
	total := int64(0)
	for _, i := range items {
		if i.Quantity > maxStock {
			return 0, false
		}
		total += i.Quantity * b.prices[i.Product]
	}
	b.writes.Add(1)
	return total, true
}

type noopDB struct{ b *answerBook }

func (d noopDB) Client(context.Context) (Client, error)          { return noopClient{d.b}, nil }
func (noopDB) Load(context.Context, string) error                { return nil }
func (noopDB) Totals(context.Context) (map[string]int64, error)  { return nil, nil }
func (noopDB) Changes(context.Context) (map[string]int64, error) { return nil, nil }
func (noopDB) Rows(context.Context, func(_, _ int64), func(_, _, _, _, _ int64)) error {
	return nil
}
func (noopDB) Settings(context.Context) (map[string]string, error) {
	return map[string]string{"saves writes": "no"}, nil
}
func (noopDB) Retries() int64 { return 0 }
func (noopDB) Close() error   { return nil }

type noopClient struct{ b *answerBook }

func (c noopClient) OrderByID(_ context.Context, id int64) (Order, bool, error) {
	o, ok := c.b.orders[id]
	return o, ok, nil
}
func (c noopClient) CustomerByEmail(_ context.Context, email string) (Customer, bool, error) {
	o, ok := c.b.customers[email]
	return o, ok, nil
}
func (c noopClient) CustomerOrders(_ context.Context, id int64) (CustomerOrders, bool, error) {
	o, ok := c.b.custOrders[id]
	return o, ok, nil
}
func (c noopClient) ProductsByCategory(context.Context) ([]Category, error) {
	return c.b.categories, nil
}
func (c noopClient) InsertOrder(context.Context, Order) error { c.b.writes.Add(1); return nil }
func (c noopClient) PlaceOrder(_ context.Context, _ Order, items []Item) (int64, bool, error) {
	t, ok := c.b.place(items)
	return t, ok, nil
}
func (c noopClient) UpdateOrder(context.Context, int64, string) (bool, error) { return true, nil }
func (c noopClient) DeleteOrder(context.Context, int64) (bool, error)         { return true, nil }
func (c noopClient) FriendsOfFriends(_ context.Context, id int64) ([]Suggestion, error) {
	return c.b.suggest[id], nil
}
func (c noopClient) Reachable3(_ context.Context, id int64) (int64, error) { return c.b.reach[id], nil }
func (c noopClient) ShortestRoute(_ context.Context, a, b int64) ([]int64, error) {
	return c.b.routeFor(a, b, 0), nil
}
func (c noopClient) FilteredRoute(_ context.Context, a, b, since int64) ([]int64, error) {
	return c.b.routeFor(a, b, since), nil
}
func (c noopClient) FriendFeed(_ context.Context, id int64) ([]FeedItem, error) {
	return c.b.feed[id], nil
}
func (c noopClient) Close() error { return nil }
