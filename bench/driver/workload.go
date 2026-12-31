package main

// What each workload asks, how each answer is checked, and the ledger of writes the database said it saved.

import (
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"math/rand/v2"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
)

const (
	maxStock     = 1_000_000 // no product ever has this many, so asking for more must be refused
	newOrderBase = int64(1_000_000_000)
	// Customers whose ID divides by this belong to the writing side of the mixed workload.
	writerEvery = 5
)

// shortEvery is how many orders there are for each one that asks for too much. Only a planted mistake changes it.
var shortEvery = 100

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
// because setting one costs a good part of what they take. If one of those hangs, the end of its burst sets a limit instead. See lateAfter.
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
	LineProducts int64            `json:"line_products"` // each line's product ID times its quantity
	Taken        map[int64]int64  `json:"taken"`         // from the stock of each product
	LineMarks    int64            `json:"line_marks"`    // of the new lines, added up
	OrderIDs     int64            `json:"order_ids"`     // the new orders' IDs, added up
	Refused      int64            `json:"refused"`
	Unknown      int64            `json:"unknown"`
	Deleted      []int64          `json:"deleted"`
	Updated      map[int64]string `json:"updated"`
	Sample       []savedOrder     `json:"sample"`
	seen         int64
}

// mark makes one number of a line. Marks can be added up in any order, and if any value of any line is wrong, so is the sum. Plain sums can't show that: they
// stay right if two lines swap their numbers. It needs a good hash. With a simple one, two wrong lines can cancel each other out.
func mark(order, number, product, quantity, price int64) int64 {
	var b [40]byte
	for i, v := range [...]int64{order, number, product, quantity, price} {
		binary.LittleEndian.PutUint64(b[8*i:], uint64(v))
	}
	sum := sha256.Sum256(b[:])
	return int64(binary.LittleEndian.Uint64(sum[:]))
}

// rowsOf is what's left of each product, and the marks of the new lines, with the names that oracle.py gives them.
func rowsOf(ctx context.Context, d DB) (map[string]int64, error) {
	out := map[string]int64{"line_marks": 0}
	err := d.Rows(ctx, func(product, left int64) { out[fmt.Sprintf("stock of %d", product)] = left },
		func(order, number, product, quantity, price int64) {
			out["line_marks"] += mark(order, number, product, quantity, price)
		})
	return out, err
}

// keep takes a sample. It has random numbers of its own, so that it doesn't change what a worker asks next.
func (l *Ledger) keep(s savedOrder) {
	l.seen++
	if len(l.Sample) < 200 {
		l.Sample = append(l.Sample, s)
	} else if i := rand.Int64N(l.seen); i < 200 {
		l.Sample[i] = s
	}
}

func (l *Ledger) merge(o *Ledger) {
	l.Orders += o.Orders
	l.OrderTotal += o.OrderTotal
	l.OrderLines += o.OrderLines
	l.LineQuantity += o.LineQuantity
	l.LineValue += o.LineValue
	l.LineProducts += o.LineProducts
	l.LineMarks += o.LineMarks
	if l.Taken == nil {
		l.Taken = map[int64]int64{}
	}
	for product, n := range o.Taken {
		l.Taken[product] += n
	}
	l.OrderIDs += o.OrderIDs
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
		r: rand.New(rand.NewPCG(seed, uint64(index)+1)), ledger: Ledger{Updated: map[int64]string{}, Taken: map[int64]int64{}}}
}

var errNoneLeft = errors.New("there are no more orders to delete")

func one[A any](w *Worker, rows []PoolRow[A]) PoolRow[A] { return rows[w.r.IntN(len(rows))] }

func (p *Points[Q]) pick(w *Worker, mixed bool) Point[Q] {
	if mixed {
		return p.Rows[p.ReadOnly[w.r.IntN(len(p.ReadOnly))]]
	}
	return p.Rows[w.r.IntN(len(p.Rows))]
}

// do runs one request. wrong is a description of a wrong answer, or "".
func (w *Worker) do(ctx context.Context, workload string) (wrong string, err error) {
	return orWrong(w.ask(ctx, workload, false))
}

func (w *Worker) ask(ctx context.Context, workload string, mixed bool) (wrong string, err error) {
	switch workload {
	case "order_by_id":
		q := w.pool.Orders.pick(w, mixed)
		got, ok, err := w.c.OrderByID(ctx, q.Q)
		if err != nil {
			return "", err
		}
		return checkPoint(q, got, ok, sumOrder), nil
	case "customer_by_email":
		q := w.pool.Customers.pick(w, mixed)
		got, ok, err := w.c.CustomerByEmail(ctx, q.Q)
		if err != nil {
			return "", err
		}
		return checkPoint(q, got, ok, sumCustomer), nil
	case "customer_orders":
		q := w.pool.CustOrders.pick(w, mixed)
		got, ok, err := w.c.CustomerOrders(ctx, q.Q)
		if err != nil {
			return "", err
		}
		return checkPoint(q, got, ok, sumCustomerOrders), nil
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
	w.note = sentence(w.r, w.note[:0], shortestNote, longestNote)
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
	if w.r.IntN(shortEvery) == 0 {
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
	w.ledger.OrderIDs += o.ID
	w.ledger.keep(savedOrder{Order: o})
	return "", nil
}

func (w *Worker) placeOrder(ctx context.Context, o Order, items []Item) (string, error) {
	want, short, quantity, products := int64(0), false, int64(0), int64(0)
	for _, it := range items {
		want += it.Quantity * w.prices[it.Product]
		quantity += it.Quantity
		products += it.Product * it.Quantity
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
	w.ledger.OrderIDs += o.ID
	w.ledger.OrderLines += int64(len(items))
	w.ledger.LineQuantity += quantity
	w.ledger.LineValue += want
	w.ledger.LineProducts += products
	for i, it := range items {
		w.ledger.Taken[it.Product] += it.Quantity
		w.ledger.LineMarks += mark(o.ID, int64(i+1), it.Product, it.Quantity, w.prices[it.Product])
	}
	w.ledger.keep(savedOrder{o, items})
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

// toDelete is how many orders a workload may still delete, and how many it had. Both are 0 for one that deletes nothing.
func (w *Work) toDelete(workload string) (left, all int64) {
	switch workload {
	case "delete_order":
		all, left = w.orders, w.orders-w.nextDelete.Load()
	case "mixed": // the other half is for updates
		all = int64(len(w.mixedOrders) - len(w.mixedOrders)/2)
		left = all - w.nextGone.Load()
	}
	return max(0, left), all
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

// checkRules tries what the database must refuse, and returns what it let through. Each is an order that can't be saved,
// so nothing may have changed afterwards.
func checkRules(ctx context.Context, d DB, w *Work) (tried int, problems []string, err error) {
	before, err := d.Changes(ctx)
	if err != nil {
		return 0, nil, err
	}
	c, err := d.Client(ctx)
	if err != nil {
		return 0, nil, err
	}
	defer c.Close()
	nobody, nothing := w.customers+1, int64(len(w.prices))
	good := []Item{{1, 1}, {2, 1}}
	for i, try := range []struct {
		what     string
		customer int64
		items    []Item // none means insert_order
		refusal  error  // nil means PlaceOrder answers "refused"
	}{
		{"one product that doesn't exist", 1, []Item{{1, 1}, {nothing, 1}}, nil},
		{"only a product that doesn't exist", 1, []Item{{nothing, 1}}, nil},
		{"more than there is of one product", 1, []Item{{1, 1}, {2, maxStock * 10}}, nil},
		{"a customer who doesn't exist, with products", nobody, good, errNoCustomer},
		{"a customer who doesn't exist", nobody, nil, errNoCustomer},
	} {
		o := Order{ID: newOrderBase + int64(i), Customer: try.customer, PlacedAt: shopEnd, Status: "new", Note: "refuse me"}
		ok := false
		if try.items == nil {
			err = c.InsertOrder(ctx, o)
		} else {
			_, ok, err = c.PlaceOrder(ctx, o, try.items)
		}
		if tried++; ok || !errors.Is(err, try.refusal) {
			problems = append(problems, fmt.Sprintf("an order for %s: accepted is %v, error is %v", try.what, ok, err))
		}
	}
	if err := c.InsertOrder(ctx, Order{ID: 1, Customer: 1, PlacedAt: shopEnd, Status: "new", Note: "refuse me"}); !errors.Is(err, errIDTaken) {
		problems = append(problems, fmt.Sprintf("a second order with ID 1 wasn't refused for its ID: %v", err))
	}
	tried++
	after, err := d.Changes(ctx)
	if err != nil {
		return tried, problems, err
	}
	if !maps.Equal(before, after) {
		problems = append(problems, fmt.Sprintf("refused orders changed something: %v became %v", before, after))
	}
	return tried, problems, nil
}

// readBack looks for the ledger's writes in the database, through the same questions an app would ask. The connections share the work.
func readBack(ctx context.Context, clients []Client, l *Ledger) (checked int, problems []string, err error) {
	var ids []int64
	var right []func(got Order, found bool) string
	expect := func(id int64, check func(got Order, found bool) string) {
		ids, right = append(ids, id), append(right, check)
	}
	for _, s := range l.Sample {
		expect(s.Order.ID, func(got Order, found bool) string {
			if found && got == s.Order {
				return ""
			}
			return fmt.Sprintf("order %d was reported saved: found is %v, got %+v, expected %+v", s.Order.ID, found, got, s.Order)
		})
	}
	n := 0
	for id, status := range l.Updated {
		if n++; n > 2000 {
			break
		}
		expect(id, func(got Order, found bool) string {
			if found && got.Status == status {
				return ""
			}
			return fmt.Sprintf("order %d was reported changed to %q: found is %v, status is %q", id, status, found, got.Status)
		})
	}
	for _, id := range l.Deleted[:min(2000, len(l.Deleted))] {
		expect(id, func(_ Order, found bool) string {
			if !found {
				return ""
			}
			return fmt.Sprintf("order %d was reported deleted, and it's still there", id)
		})
	}
	var next atomic.Int64
	var wg sync.WaitGroup
	var mu sync.Mutex
	for _, c := range clients {
		wg.Go(func() {
			for i := next.Add(1) - 1; i < int64(len(ids)); i = next.Add(1) - 1 {
				got, found, failed := c.OrderByID(ctx, ids[i])
				mu.Lock()
				if failed != nil {
					err = errors.Join(err, failed)
				} else {
					checked++
					if p := right[i](got, found); p != "" {
						problems = append(problems, p)
					}
				}
				stop := err != nil
				mu.Unlock()
				if stop {
					return
				}
			}
		})
	}
	wg.Wait()
	return checked, problems, err
}
