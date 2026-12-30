package main

// What each workload asks, how each answer is checked, and the ledger of writes the database said it saved.

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand/v2"
	"os"
	"path/filepath"
	"sync/atomic"
)

const (
	maxStock     = 1_000_000 // no product ever has this many, so asking for more must be refused
	newOrderBase = int64(1_000_000_000)
	// Customers whose ID divides by this belong to the writing side of the mixed workload.
	writerEvery = 5
)

var workloadNames = []string{
	"order_by_id", "customer_by_email", "customer_orders", "insert_order", "place_order", "update_order", "delete_order",
	"mixed", "products_by_category", "friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed",
}

func isWrite(w string) bool {
	switch w {
	case "insert_order", "place_order", "update_order", "delete_order", "mixed":
		return true
	}
	return false
}

// slowKind says whether a workload gets a time limit on every request. The point reads and writes skip it,
// because setting one costs a good part of what they take. A watchdog stops the whole run if one of those hangs.
func slowKind(w string) bool {
	switch w {
	case "products_by_category", "friends_of_friends", "reachable_3", "shortest_route", "filtered_route", "friend_feed":
		return true
	}
	return false
}

// Work is everything the clients share.
type Work struct {
	pool                 *Pool
	prices               []int64
	customers, orders    int64
	mixedOrders          []int64 // loaded orders that belong to writing customers, shuffled
	readOrders           []PoolRow[Order]
	readCustomers        []PoolRow[Customer]
	readCustOrders       []PoolRow[CustomerOrders]
	nextOrder            atomic.Int64
	nextDelete, nextGone atomic.Int64
	lastStatus           []uint8 // by order ID: 0 is the loaded status, and n is newStatuses[n-1]
}

// Statuses that updates use. None of them is in the loaded data.
var newStatuses = []string{"on hold", "collected", "cancelled"}

func loadWork(poolDir string) (*Work, error) {
	p, err := loadPool(poolDir)
	if err != nil {
		return nil, err
	}
	w := &Work{pool: p}
	if w.prices, err = readPrices(filepath.Join(poolDir, "prices.txt")); err != nil {
		return nil, err
	}
	if w.mixedOrders, err = readPrices(filepath.Join(poolDir, "mixed_orders.txt")); err != nil {
		return nil, err
	}
	w.mixedOrders = w.mixedOrders[1:]
	raw, err := os.ReadFile(filepath.Join(poolDir, "totals.json"))
	if err != nil {
		return nil, err
	}
	t := map[string]int64{}
	if err := json.Unmarshal(raw, &t); err != nil {
		return nil, err
	}
	w.customers, w.orders = t["customers"], t["orders"]
	w.lastStatus = make([]uint8, w.orders+1)
	for _, r := range p.Orders {
		if r.Answer.Customer%writerEvery != 0 || !r.Found {
			w.readOrders = append(w.readOrders, r)
		}
	}
	for _, r := range p.Customers {
		if r.Answer.ID%writerEvery != 0 || !r.Found {
			w.readCustomers = append(w.readCustomers, r)
		}
	}
	for _, r := range p.CustOrders {
		if r.N1%writerEvery != 0 {
			w.readCustOrders = append(w.readCustOrders, r)
		}
	}
	return w, nil
}

type savedOrder struct {
	Order Order  `json:"order"`
	Items []Item `json:"items,omitempty"`
}

// Ledger is what the database said it saved. One per client, merged at the end.
type Ledger struct {
	Orders       int64            `json:"orders"`
	OrderTotal   int64            `json:"order_total"`
	OrderLines   int64            `json:"order_lines"`
	LineQuantity int64            `json:"line_quantity"`
	LineValue    int64            `json:"line_value"`
	Refused      int64            `json:"refused"`
	Unknown      int64            `json:"unknown"`
	Deleted      []int64          `json:"deleted"`
	Updated      map[int64]string `json:"updated"`
	Sample       []savedOrder     `json:"sample"`
	seen         int64
}

func (l *Ledger) keep(r *rand.Rand, s savedOrder) {
	l.seen++
	if len(l.Sample) < 200 {
		l.Sample = append(l.Sample, s)
	} else if i := r.Int64N(l.seen); i < 200 {
		l.Sample[i] = s
	}
}

func (l *Ledger) merge(o *Ledger) {
	l.Orders += o.Orders
	l.OrderTotal += o.OrderTotal
	l.OrderLines += o.OrderLines
	l.LineQuantity += o.LineQuantity
	l.LineValue += o.LineValue
	l.Refused += o.Refused
	l.Unknown += o.Unknown
	l.Deleted = append(l.Deleted, o.Deleted...)
	l.Sample = append(l.Sample, o.Sample...)
	if l.Updated == nil {
		l.Updated = map[int64]string{}
	}
	for k, v := range o.Updated {
		l.Updated[k] = v
	}
}

// Worker is one client's state.
type Worker struct {
	*Work
	c      Client
	r      *rand.Rand
	index  int64 // which client this is
	of     int64 // out of how many
	ledger Ledger
	note   []byte
}

func newWorker(w *Work, c Client, index, of int, seed uint64) *Worker {
	return &Worker{Work: w, c: c, index: int64(index), of: int64(of),
		r: rand.New(rand.NewPCG(seed, uint64(index)+1)), ledger: Ledger{Updated: map[int64]string{}}}
}

var errNoneLeft = errors.New("there are no more orders to delete")

func one[A any](w *Worker, rows []PoolRow[A]) PoolRow[A] { return rows[w.r.IntN(len(rows))] }

// do runs one request. wrong is a description of a wrong answer, or "".
func (w *Worker) do(ctx context.Context, workload string) (wrong string, err error) {
	return w.ask(ctx, workload, false)
}

func (w *Worker) ask(ctx context.Context, workload string, mixed bool) (wrong string, err error) {
	switch workload {
	case "order_by_id":
		rows := w.pool.Orders
		if mixed {
			rows = w.readOrders
		}
		q := one(w, rows)
		got, ok, err := w.c.OrderByID(ctx, q.N1)
		if err != nil {
			return "", err
		}
		return checkRow(q, got, ok), nil
	case "customer_by_email":
		rows := w.pool.Customers
		if mixed {
			rows = w.readCustomers
		}
		q := one(w, rows)
		got, ok, err := w.c.CustomerByEmail(ctx, q.S)
		if err != nil {
			return "", err
		}
		return checkRow(q, got, ok), nil
	case "customer_orders":
		rows := w.pool.CustOrders
		if mixed {
			rows = w.readCustOrders
		}
		q := one(w, rows)
		got, ok, err := w.c.CustomerOrders(ctx, q.N1)
		if err != nil {
			return "", err
		}
		return checkCustomerOrders(q, got, ok), nil
	case "products_by_category":
		got, err := w.c.ProductsByCategory(ctx)
		if err != nil {
			return "", err
		}
		return checkList(w.pool.Categories[0], got), nil
	case "friends_of_friends":
		q := one(w, w.pool.Suggest)
		got, err := w.c.FriendsOfFriends(ctx, q.N1)
		if err != nil {
			return "", err
		}
		return checkList(q, got), nil
	case "reachable_3":
		q := one(w, w.pool.Reach)
		got, err := w.c.Reachable3(ctx, q.N1)
		if err != nil {
			return "", err
		}
		return checkRow(q, got, true), nil
	case "shortest_route":
		q := one(w, w.pool.Route)
		got, err := w.c.ShortestRoute(ctx, q.N1, q.N2)
		if err != nil {
			return "", err
		}
		return checkRoute(q, got), nil
	case "filtered_route":
		q := one(w, w.pool.Filtered)
		got, err := w.c.FilteredRoute(ctx, q.N1, q.N2, q.N3)
		if err != nil {
			return "", err
		}
		return checkRoute(q, got), nil
	case "friend_feed":
		q := one(w, w.pool.Feed)
		got, err := w.c.FriendFeed(ctx, q.N1)
		if err != nil {
			return "", err
		}
		return checkList(q, got), nil

	case "insert_order":
		return w.insertOrder(ctx, w.newOrder(mixed))
	case "place_order":
		return w.placeOrder(ctx, w.newOrder(mixed), w.newItems())
	case "update_order":
		return w.updateOrder(ctx, mixed)
	case "delete_order":
		return w.deleteOrder(ctx, mixed)
	case "mixed":
		// 80 reads to 20 writes.
		switch n := w.r.IntN(100); {
		case n < 40:
			return w.ask(ctx, "order_by_id", true)
		case n < 55:
			return w.ask(ctx, "customer_by_email", true)
		case n < 80:
			return w.ask(ctx, "customer_orders", true)
		case n < 88:
			return w.ask(ctx, "place_order", true)
		case n < 92:
			return w.ask(ctx, "insert_order", true)
		case n < 98:
			return w.ask(ctx, "update_order", true)
		default:
			return w.ask(ctx, "delete_order", true)
		}
	}
	return "", fmt.Errorf("unknown workload %q", workload)
}

func (w *Worker) newOrder(mixed bool) Order {
	n := w.nextOrder.Add(1)
	customer := 1 + w.r.Int64N(w.customers)
	if mixed {
		customer = writerEvery * (1 + w.r.Int64N(w.customers/writerEvery))
	}
	w.note = sentence(w.r, w.note[:0], 10, 110)
	return Order{ID: newOrderBase + n, Customer: customer, PlacedAt: shopEnd + n*1000, Status: "new", Note: string(w.note)}
}

// newItems picks 1 to 5 different products, in ID order. One order in 100 asks for more than there is.
func (w *Worker) newItems() []Item {
	n := 1 + w.r.IntN(5)
	items := make([]Item, 0, 5)
next:
	for len(items) < n {
		p := 1 + w.r.Int64N(int64(len(w.prices)-1))
		at := len(items)
		for i, it := range items {
			if it.Product == p {
				continue next
			}
			if it.Product > p && at == len(items) {
				at = i
			}
		}
		items = append(items, Item{})
		copy(items[at+1:], items[at:])
		items[at] = Item{p, 1 + w.r.Int64N(4)}
	}
	if w.r.IntN(100) == 0 {
		items[w.r.IntN(n)].Quantity = maxStock * 10
	}
	return items
}

func (w *Worker) note1(err error) error {
	if errors.Is(err, errUnknown) {
		w.ledger.Unknown++
	}
	return err
}

func (w *Worker) insertOrder(ctx context.Context, o Order) (string, error) {
	o.Total = 100 + w.r.Int64N(100_000)
	if err := w.c.InsertOrder(ctx, o); err != nil {
		return "", w.note1(err)
	}
	w.ledger.Orders++
	w.ledger.OrderTotal += o.Total
	w.ledger.keep(w.r, savedOrder{Order: o})
	return "", nil
}

func (w *Worker) placeOrder(ctx context.Context, o Order, items []Item) (string, error) {
	want, short, quantity := int64(0), false, int64(0)
	for _, it := range items {
		want += it.Quantity * w.prices[it.Product]
		quantity += it.Quantity
		short = short || it.Quantity > maxStock
	}
	total, ok, err := w.c.PlaceOrder(ctx, o, items)
	if err != nil {
		return "", w.note1(err)
	}
	if ok == short {
		return fmt.Sprintf("order %d: accepted is %v, expected %v", o.ID, ok, !short), nil
	}
	if !ok {
		w.ledger.Refused++
		return "", nil
	}
	o.Total = want
	w.ledger.Orders++
	w.ledger.OrderTotal += want
	w.ledger.OrderLines += int64(len(items))
	w.ledger.LineQuantity += quantity
	w.ledger.LineValue += want
	w.ledger.keep(w.r, savedOrder{o, items})
	if total != want {
		return fmt.Sprintf("order %d: total is %d, expected %d", o.ID, total, want), nil
	}
	return "", nil
}

// updateOrder only touches orders that belong to this client, so the last status it was told about is the one that must be stored.
func (w *Worker) updateOrder(ctx context.Context, mixed bool) (string, error) {
	var id int64
	if mixed { // the first half of the list is for updates, and the second half for deletes
		half := int64(len(w.mixedOrders) / 2)
		id = w.mixedOrders[w.r.Int64N(half/w.of)*w.of+w.index]
	} else {
		id = w.r.Int64N(w.orders/w.of)*w.of + w.index + 1
	}
	// Always a different status from the one stored, because a database may skip a write that changes nothing.
	next := w.lastStatus[id] + 1
	if int(next) > len(newStatuses) {
		next = 1
	}
	status := newStatuses[next-1]
	ok, err := w.c.UpdateOrder(ctx, id, status)
	if err != nil {
		return "", w.note1(err)
	}
	w.lastStatus[id] = next
	if !ok {
		return fmt.Sprintf("order %d wasn't found to update", id), nil
	}
	w.ledger.Updated[id] = status
	return "", nil
}

func (w *Worker) deleteOrder(ctx context.Context, mixed bool) (string, error) {
	var id int64
	if mixed {
		i := int64(len(w.mixedOrders)/2) + w.nextGone.Add(1) - 1
		if i >= int64(len(w.mixedOrders)) {
			return "", errNoneLeft
		}
		id = w.mixedOrders[i]
	} else {
		i := w.nextDelete.Add(1) - 1
		if i >= w.orders {
			return "", errNoneLeft
		}
		id = int64(scatter(int(i), int(w.orders))) + 1
	}
	ok, err := w.c.DeleteOrder(ctx, id)
	if err != nil {
		return "", w.note1(err)
	}
	if !ok {
		return fmt.Sprintf("order %d wasn't found to delete", id), nil
	}
	w.ledger.Deleted = append(w.ledger.Deleted, id)
	return "", nil
}

// readBack looks for the ledger's writes in the database, through the same questions an app would ask.
func readBack(ctx context.Context, c Client, l *Ledger) (checked int, problems []string, err error) {
	bad := func(f string, a ...any) { problems = append(problems, fmt.Sprintf(f, a...)) }
	for _, s := range l.Sample {
		got, ok, err := c.OrderByID(ctx, s.Order.ID)
		if err != nil {
			return checked, problems, err
		}
		if checked++; !ok || got != s.Order {
			bad("order %d was reported saved: found is %v, got %+v, expected %+v", s.Order.ID, ok, got, s.Order)
		}
	}
	n := 0
	for id, status := range l.Updated {
		if n++; n > 2000 {
			break
		}
		got, ok, err := c.OrderByID(ctx, id)
		if err != nil {
			return checked, problems, err
		}
		if checked++; !ok || got.Status != status {
			bad("order %d was reported changed to %q: found is %v, status is %q", id, status, ok, got.Status)
		}
	}
	for i, id := range l.Deleted {
		if i >= 2000 {
			break
		}
		_, ok, err := c.OrderByID(ctx, id)
		if err != nil {
			return checked, problems, err
		}
		if checked++; ok {
			bad("order %d was reported deleted, and it's still there", id)
		}
	}
	return checked, problems, nil
}
