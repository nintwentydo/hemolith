package main

import (
	"math/rand/v2"
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestSameSeedSameBytes(t *testing.T) {
	read := func(seed uint64) map[string]string {
		dir := t.TempDir()
		if err := generate(dir, "tiny", seed); err != nil {
			t.Fatal(err)
		}
		out := map[string]string{}
		names, _ := filepath.Glob(filepath.Join(dir, "*"))
		for _, n := range names {
			b, err := os.ReadFile(n)
			if err != nil {
				t.Fatal(err)
			}
			out[filepath.Base(n)] = string(b)
		}
		return out
	}
	a, b, c := read(1), read(1), read(2)
	if len(a) != 9 {
		t.Fatalf("expected 8 CSV files and a manifest, got %d", len(a))
	}
	for n := range a {
		if a[n] != b[n] {
			t.Errorf("%s changed between two runs with one seed", n)
		}
		if a[n] == c[n] {
			t.Errorf("%s is the same for two seeds", n)
		}
	}
}

func TestFriendGraphShape(t *testing.T) {
	size := sizes["small"]
	edges := friendships(stream(5, "friendships"), size)
	degree := make([]int, size.People+1)
	near := map[int][]int{}
	for i, e := range edges {
		a, b := int(e>>32), int(e&0xffffffff)
		if a >= b || a < 1 || b > size.People {
			t.Fatalf("bad pair %d-%d", a, b)
		}
		if i > 0 && edges[i-1] == e {
			t.Fatalf("pair %d-%d appears twice", a, b)
		}
		degree[a]++
		degree[b]++
		near[a] = append(near[a], b)
		near[b] = append(near[b], a)
	}
	lonely, most := 0, 0
	for _, d := range degree[1:] {
		if d == 0 {
			lonely++
		}
		most = max(most, d)
	}
	if lonely < size.People/200 {
		t.Errorf("only %d people have no friends", lonely)
	}
	if most > maxFriends || most < 300 {
		t.Errorf("the most popular person has %d friends", most)
	}
	// How often are two of my friends friends with each other? In a random graph this size it's about 1 in 450.
	r := rand.New(rand.NewPCG(1, 1))
	closed, tried := 0, 0
	for range 20_000 {
		p := 1 + r.IntN(size.People)
		if f := near[p]; len(f) > 1 {
			a, b := f[r.IntN(len(f))], f[r.IntN(len(f))]
			if a != b {
				tried++
				if slices.Contains(near[a], b) {
					closed++
				}
			}
		}
	}
	if share := float64(closed) / float64(tried); share < 0.05 {
		t.Errorf("only %.3f of friend pairs know each other", share)
	} else {
		t.Logf("%.3f of friend pairs know each other, most friends %d, lonely %d", share, most, lonely)
	}
}

func TestScatterVisitsEverythingOnce(t *testing.T) {
	for _, n := range []int{1, 2, 3, 10, 500, 2000, 99_991} {
		seen := make([]bool, n)
		for i := range n {
			if s := scatter(i, n); seen[s] {
				t.Fatalf("%d of %d comes up twice", s, n)
			} else {
				seen[s] = true
			}
		}
	}
}

func TestItemsAreSortedAndDifferent(t *testing.T) {
	w := newWorker(&Work{prices: make([]int64, 8)}, nil, 0, 1, 3)
	short := 0
	for range 20_000 {
		items := w.newItems()
		if len(items) < 1 || len(items) > 5 {
			t.Fatalf("%d items", len(items))
		}
		for i, it := range items {
			if it.Product < 1 || it.Product > 7 || i > 0 && items[i-1].Product >= it.Product {
				t.Fatalf("bad items %v", items)
			}
			if it.Quantity > maxStock {
				short++
			}
		}
	}
	if short < 120 || short > 290 {
		t.Errorf("%d in 20,000 ask for too much, expected about 200", short)
	}
}

func TestChecksNoticeWrongAnswers(t *testing.T) {
	o := Order{ID: 1, Customer: 2, PlacedAt: 3, Status: "new", Total: 4, Note: "x"}
	q := PoolRow[Order]{N1: 1, Found: true, Answer: o}
	changed := o
	changed.Total++
	if checkRow(q, o, true) != "" || checkRow(q, changed, true) == "" || checkRow(q, o, false) == "" {
		t.Error("order_by_id")
	}
	co := PoolRow[CustomerOrders]{Found: true, Answer: CustomerOrders{"Ada", []OrderBrief{{ID: 9}, {ID: 8}}}}
	if checkCustomerOrders(co, CustomerOrders{"Ada", []OrderBrief{{ID: 9}, {ID: 8}}}, true) != "" ||
		checkCustomerOrders(co, CustomerOrders{"Ada", []OrderBrief{{ID: 8}, {ID: 9}}}, true) == "" ||
		checkCustomerOrders(co, CustomerOrders{"Ada", []OrderBrief{{ID: 9}}}, true) == "" {
		t.Error("customer_orders")
	}
	route := PoolRow[int64]{N1: 5, N2: 7, Found: true, Answer: 2}
	for _, c := range []struct {
		route []int64
		ok    bool
	}{{[]int64{5, 6, 7}, true}, {[]int64{5, 7}, false}, {[]int64{5, 6, 8}, false}, {nil, false}, {[]int64{}, false}} {
		if (checkRoute(route, c.route) == "") != c.ok {
			t.Errorf("route %v", c.route)
		}
	}
	none := PoolRow[int64]{N1: 5, N2: 7}
	if checkRoute(none, nil) != "" || checkRoute(none, []int64{5, 7}) == "" {
		t.Error("no route")
	}
}
