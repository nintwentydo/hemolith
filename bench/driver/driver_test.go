package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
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
	if short := itemsAskingForTooMuch(t); short < 120 || short > 290 {
		t.Errorf("%d in 20,000 ask for too much, expected about 200", short)
	}
	// Accepting such an order is a mistake that we plant. A slow server gets to few orders, so then there are more of them.
	usual := shortEvery
	defer func() { shortEvery = usual }()
	if _, err := plantMistake(context.Background(), nil, "oversell"); err != nil {
		t.Fatal(err)
	}
	if short := itemsAskingForTooMuch(t); short < 1800 || short > 2200 {
		t.Errorf("%d in 20,000 ask for too much with the mistake planted, expected about 2,000", short)
	}
}

func itemsAskingForTooMuch(t *testing.T) int {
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
	return short
}

func TestChecksNoticeWrongAnswers(t *testing.T) {
	o := Order{ID: 1, Customer: 2, PlacedAt: 3, Status: "new", Total: 4, Note: "x"}
	q := Point[int64]{1, sumOrder(o)}
	for _, change := range []func(*Order){func(o *Order) { o.ID++ }, func(o *Order) { o.Customer++ }, func(o *Order) { o.PlacedAt++ },
		func(o *Order) { o.Status = "sent" }, func(o *Order) { o.Total++ }, func(o *Order) { o.Note += " " }} {
		changed := o
		change(&changed)
		if checkPoint(q, changed, true, sumOrder) == "" {
			t.Errorf("order_by_id let %+v through", changed)
		}
	}
	if checkPoint(q, o, true, sumOrder) != "" || checkPoint(q, o, false, sumOrder) == "" || checkPoint(Point[int64]{Q: 1}, o, true, sumOrder) == "" {
		t.Error("order_by_id")
	}
	right := CustomerOrders{"Ada", []OrderBrief{{ID: 9}, {ID: 8}}}
	co := Point[int64]{1, sumCustomerOrders(right)}
	if checkPoint(co, CustomerOrders{"Ada", []OrderBrief{{ID: 9}, {ID: 8}}}, true, sumCustomerOrders) != "" {
		t.Error("customer_orders refused a right answer")
	}
	for _, bad := range []CustomerOrders{{"Ada", []OrderBrief{{ID: 8}, {ID: 9}}}, {"Ada", []OrderBrief{{ID: 9}}}, {"Bea", right.Orders}, {Name: "Ada"},
		{"Ada", []OrderBrief{{ID: 9}, {ID: 8}, {}}}} {
		if checkPoint(co, bad, true, sumCustomerOrders) == "" {
			t.Errorf("customer_orders let %+v through", bad)
		}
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

func TestTimesAreWithinOnePercent(t *testing.T) {
	r := rand.New(rand.NewPCG(4, 4))
	var a, b times
	var all []time.Duration
	for i := range 200_000 {
		d := time.Duration(math.Exp(r.Float64() * 23)) // from 1 ns to 10 s
		all = append(all, d)
		if i%2 == 0 {
			a.add(d)
		} else {
			b.add(d)
		}
	}
	a.merge(&b)
	slices.Sort(all)
	for _, share := range []float64{0, 0.5, 0.95, 0.99, 0.9999} {
		want := float64(all[int(share*float64(len(all)))]) / 1000
		if got := a.at(share); math.Abs(got-want) > 0.01*want {
			t.Errorf("%v of them: got %v us, expected %v", share, got, want)
		}
	}
	if a.total != 200_000 || a.slowest != all[len(all)-1] {
		t.Errorf("total %d, slowest %v", a.total, a.slowest)
	}
}

func TestLevel(t *testing.T) {
	var warming, filling []Stretch
	for i := range 16 {
		warming = append(warming, Stretch{PerSecond: 1000, CPU: 300 * (1 + math.Exp(-float64(i)/2)), Reads: 0.01})
		filling = append(filling, Stretch{PerSecond: 1000, CPU: 300, Reads: 4 * math.Exp(-float64(i)/2)})
	}
	for k, want := range map[int]bool{3: false, 4: false, 6: false, 16: true} {
		if level(warming[:k]) != want {
			t.Errorf("after %d stretches at one speed, with requests getting cheaper, level is %v", k, !want)
		}
	}
	for k, want := range map[int]bool{4: false, 7: false, 16: true} {
		if level(filling[:k]) != want {
			t.Errorf("after %d stretches with a cache still filling, level is %v", k, !want)
		}
	}
	if !level([]Stretch{{PerSecond: 900, CPU: 300}, {PerSecond: 4000, CPU: 350}, {PerSecond: 100, CPU: 290}, {PerSecond: 2000, CPU: 410}}) {
		t.Error("other programs came and went, and nothing got cheaper, so it's level")
	}
	// What a cold Neo4j really did in 90 seconds of delete_order, in pairs of stretches. It looked level for a while on the way down.
	neo4j := []Stretch{{CPU: 15527}, {CPU: 4921}, {CPU: 3271}, {CPU: 2632}, {CPU: 2350}, {CPU: 1213}, {CPU: 952}}
	for k := range neo4j {
		if level(neo4j[:k+1]) {
			t.Errorf("a cold Neo4j passed as warm after %d stretches", k+1)
		}
	}
}

// tiny is the only set where times tie, so it's the only one that can catch a wrong tie rule.
// oracle.py counts the questions that depend on this, and refuses to write answers without them.
func TestTinyHasTimesThatTie(t *testing.T) {
	dir := t.TempDir()
	if err := generate(dir, "tiny", 20261230); err != nil {
		t.Fatal(err)
	}
	for file, owner := range map[string]int{"orders.csv": 1, "posts.csv": 1} {
		ties, backwards := 0, 0
		last, seen := int64(0), map[string]bool{}
		err := eachRow(filepath.Join(dir, file), func(cols [][]byte) error {
			key := string(cols[owner]) + "/" + string(cols[2])
			if seen[key] {
				ties++
			}
			seen[key] = true
			at, err := strconv.ParseInt(string(cols[2]), 10, 64)
			if at < last {
				backwards++
			}
			last = at
			return err
		})
		if err != nil {
			t.Fatal(err)
		}
		if ties < 100 || backwards < 100 {
			t.Errorf("%s: %d rows share an owner and a time with another, and %d are older than the row before", file, ties, backwards)
		}
	}
}

func TestCPUOfAnEmbeddedDatabaseIsCountedOnce(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "cpu.stat"), []byte("usage_usec 3000000\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if got := (meter{cgroup: dir}).now().server; got != 3 {
		t.Errorf("a server's container used 3 seconds, and we read %v", got)
	}
	if got := (meter{cgroup: dir, embedded: true}).now().server; got != 0 {
		t.Errorf("an embedded database's container holds the client too, so it should add nothing, and it added %v", got)
	}
}

func TestSmallerRunsReuseTheSameClients(t *testing.T) {
	db := &countingDB{}
	b := &Bench{db: db}
	for _, n := range []int{8, 32, 1, 32} {
		c, err := b.connect(context.Background(), n)
		if err != nil || len(c) != n {
			t.Fatalf("asked for %d, got %d, %v", n, len(c), err)
		}
	}
	if n := db.opened.Load(); n != 32 {
		t.Errorf("opened %d", n)
	}
}

type countingDB struct {
	DB
	opened atomic.Int64
}

func (d *countingDB) Client(context.Context) (Client, error) { d.opened.Add(1); return nil, nil }

type warmDB struct {
	DB
	mu    sync.Mutex
	asked map[*warmClient]bool
}

type warmClient struct {
	Client
	db *warmDB
}

func (d *warmDB) Client(context.Context) (Client, error) { return &warmClient{db: d}, nil }

func (c *warmClient) OrderByID(context.Context, int64) (Order, bool, error) {
	c.db.mu.Lock()
	defer c.db.mu.Unlock()
	c.db.asked[c] = true
	return Order{}, false, nil
}

// Figures with one client can only be compared if both runs had warmed up the same way, whatever else was timed.
func TestEveryRunWarmsUpWithAsManyClients(t *testing.T) {
	defer func(f *os.File) { os.Stdin = f }(os.Stdin)
	os.Stdin, _ = os.Open(os.DevNull) // so it's never told to go
	work := &Work{pool: &Pool{}}
	work.pool.Orders.Rows = make([]Point[int64], 1)
	for _, counts := range [][]int{{1}, {1, 8, 32}} {
		db := &warmDB{asked: map[*warmClient]bool{}}
		if err := timeAll(context.Background(), &Bench{db: db, work: work}, []string{"order_by_id"}, counts, 1, 0, 0, 0, t.TempDir(), "", 4); err == nil || !strings.Contains(err.Error(), "told to stop") {
			t.Fatal(err)
		}
		if len(db.asked) != 32 {
			t.Errorf("with %v to time, %d clients warmed it up", counts, len(db.asked))
		}
	}
}

func TestPlantingNeedsSomethingToBreak(t *testing.T) {
	q := map[string]string{"a": "ORDER BY id DESC"}
	if err := change(q, "id DESC", "id ASC", "a"); err != nil || q["a"] != "ORDER BY id ASC" {
		t.Errorf("%v %q", err, q["a"])
	}
	if change(q, "id DESC", "id ASC", "a") == nil || change(q, "id DESC", "id ASC", "gone") == nil {
		t.Error("a mistake that changes nothing went unnoticed")
	}
}

func TestHemolithIDsKeepTheirNumbersAndTheirOrder(t *testing.T) {
	shape := regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
	last := ""
	for _, n := range []int64{0, 1, 2, 65535, 65536, 65537, 45_000_000, newOrderBase, newOrderBase + 1, 2 * newOrderBase} {
		id := hemolithID(n)
		if !shape.MatchString(id) {
			t.Errorf("%d became %s, which isn't a UUIDv7", n, id)
		}
		if id <= last || id != hemolithID(n) {
			t.Errorf("%d became %s, after %s", n, id, last)
		}
		last = id
		var back asNumber
		if err := json.Unmarshal([]byte(`"`+id+`"`), &back); err != nil || int64(back) != n {
			t.Errorf("%d became %s and came back as %d (%v)", n, id, back, err)
		}
	}
	var back asNumber
	for _, bad := range []string{`"5"`, `null`, `""`, `"zzzzzzzz-zzzz-7000-8000-000000000000"`} {
		if json.Unmarshal([]byte(bad), &back) == nil && bad != "null" {
			t.Errorf("%s was read as an ID", bad)
		}
	}
}

// saved answers like a database that holds these orders.
type saved struct {
	Client
	orders map[int64]Order
}

func (s saved) OrderByID(_ context.Context, id int64) (Order, bool, error) {
	if id < 0 {
		return Order{}, false, errors.New("gone away")
	}
	o, ok := s.orders[id]
	return o, ok, nil
}

func TestReadingBackNoticesEachKindOfLoss(t *testing.T) {
	l := Ledger{Updated: map[int64]string{1: "sent", 2: "paid"}, Deleted: []int64{3, 4}}
	db := saved{orders: map[int64]Order{1: {ID: 1, Status: "sent"}, 2: {ID: 2, Status: "paid"}}}
	for id := newOrderBase; id < newOrderBase+500; id++ {
		o := Order{ID: id, Customer: 7, Total: id % 9, Status: "new"}
		db.orders[id] = o
		l.Sample = append(l.Sample, savedOrder{Order: o})
	}
	clients := []Client{db, db, db}
	check := func(what string, wrong int) {
		t.Helper()
		checked, problems, err := readBack(context.Background(), clients, &l)
		if err != nil || checked != 504 || len(problems) != wrong {
			t.Errorf("%s: checked %d, %d problems, error %v", what, checked, len(problems), err)
		}
	}
	check("all there", 0)
	delete(db.orders, newOrderBase+3)
	check("one order lost", 1)
	db.orders[newOrderBase+4] = Order{ID: newOrderBase + 4, Customer: 7, Status: "new", Total: 99}
	check("one total wrong", 2)
	db.orders[2] = Order{ID: 2, Status: "new"}
	check("one change lost", 3)
	db.orders[3] = Order{ID: 3}
	check("one deleted order back", 4)
	l.Sample = append(l.Sample, savedOrder{Order: Order{ID: -1}})
	if _, _, err := readBack(context.Background(), clients, &l); err == nil {
		t.Error("a failed read went unnoticed")
	}
}

// deaf is a database where one client's question never gets an answer. Everything else works.
type deaf struct {
	DB
	clients atomic.Int64
	answers bool // whether it still answers on another connection
	takes   time.Duration
	early   atomic.Int64 // how many questions about friends it answers before it stops
}

type deafClient struct {
	Client
	db    *deaf
	never bool
}

func (d *deaf) Client(context.Context) (Client, error) {
	return &deafClient{db: d, never: d.clients.Add(1) == 1}, nil
}

func (d *deaf) Retries() int64 { return 0 }

func (d *deaf) Settings(ctx context.Context) (map[string]string, error) {
	if !d.answers {
		<-ctx.Done()
	}
	time.Sleep(d.takes)
	return nil, ctx.Err()
}

func (c *deafClient) OrderByID(ctx context.Context, _ int64) (Order, bool, error) {
	if c.never {
		<-ctx.Done()
	}
	return Order{}, false, ctx.Err()
}

func (c *deafClient) Reachable3(ctx context.Context, _ int64) (int64, error) {
	if c.db.early.Add(-1) >= 0 {
		return 0, nil
	}
	<-ctx.Done()
	return 0, ctx.Err()
}

func (c *deafClient) DeleteOrder(context.Context, int64) (bool, error) {
	time.Sleep(time.Millisecond)
	return true, nil
}

func (c *deafClient) Close() error { return nil }

// A short request that never gets an answer has to be counted, and the run goes on. Without its own limit it would wait for ever.
func TestARequestWithNoAnswerIsCounted(t *testing.T) {
	defer func(a, b time.Duration) { lateAfter, lookFor = a, b }(lateAfter, lookFor)
	lateAfter, lookFor = 50*time.Millisecond, 100*time.Millisecond
	work := &Work{pool: &Pool{}}
	work.pool.Orders.Rows = make([]Point[int64], 1)
	b := &Bench{name: "deaf", db: &deaf{answers: true}, work: work, limit: time.Second}
	began := time.Now()
	s, err := b.burst(context.Background(), "order_by_id", 2, 20*time.Millisecond, 1)
	if err != nil {
		t.Fatal(err)
	}
	if took := time.Since(began); took < 150*time.Millisecond || took > 5*time.Second {
		t.Errorf("it gave up after %v", took)
	}
	first, second := s.tallies[0], s.tallies[1]
	if first.timeouts+second.timeouts != 1 || first.errors+second.errors != 1 {
		t.Errorf("one request got no answer, and it counted %d and %d timeouts, %d and %d errors", first.timeouts, second.timeouts, first.errors, second.errors)
	}
	for _, answers := range []bool{true, false} {
		b.db = &deaf{answers: answers}
		if said, there := b.stillThere(context.Background()); there != answers || strings.HasPrefix(said, "but another connection got its answer") != answers {
			t.Errorf("when the server answers is %v, it says: %s", answers, said)
		}
	}
}

// Asking whether the server is still there takes time too, but by then nobody is waiting for an answer to a question.
func TestLookingAtTheServerIsNotAStop(t *testing.T) {
	work := &Work{pool: &Pool{Reach: make([]PoolRow[int64], 1)}}
	b := &Bench{db: &deaf{answers: true, takes: 1200 * time.Millisecond}, work: work, limit: 10 * time.Millisecond}
	began := time.Now()
	s, err := b.burst(context.Background(), "reachable_3", 1, 20*time.Millisecond, 1)
	if err != nil || s.tallies[0].timeouts == 0 || time.Since(began) < time.Second {
		t.Fatalf("it never looked: %v, %d timeouts after %v", err, s.tallies[0].timeouts, time.Since(began))
	}
	if len(s.stops) > 0 {
		t.Errorf("it took that for a stop: %v", s.stops)
	}
}

// A repeat that ran out of orders is shorter than the others, so it's left out.
func TestOnlyWholeRepeatsCount(t *testing.T) {
	for _, c := range []struct {
		orders int64
		whole  bool
	}{{150, true}, {10, false}} {
		b := &Bench{db: &deaf{}, work: &Work{pool: &Pool{}, orders: c.orders}, limit: time.Second}
		m, err := b.measure(context.Background(), "delete_order", 1, 100, 0, 40*time.Millisecond, 4)
		if err != nil {
			t.Fatal(err)
		}
		if !m.StoppedEarly || m.Repeats == nil || (len(m.Repeats) > 0) != c.whole || m.Errors > 0 {
			t.Fatalf("with %d orders: %+v", c.orders, m)
		}
		for _, r := range m.Repeats {
			if r.Seconds < 0.04 {
				t.Errorf("a repeat of %v s counts", r.Seconds)
			}
		}
	}
}

func TestHemolithAsksForTheFeedInTheWayItSays(t *testing.T) {
	var asked string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set(requestName, r.Header.Get(requestName))
		var q hemolithRequest
		if r.URL.Path == "/health" || json.NewDecoder(r.Body).Decode(&q) != nil {
			return
		}
		row := fmt.Sprintf(`["%s", 9, "%s", "Ann", "Hi", 2]`, hemolithID(5), hemolithID(7))
		if asked = "one request"; strings.Contains(q.Query, "from paths(") {
			asked = "the client picks"
			row = fmt.Sprintf(`["%s", "Ann", [["%s", 9, "Hi", 2]]]`, hemolithID(7), hemolithID(5))
		}
		fmt.Fprintf(w, `{"rows": [%s], "complete": true}`, row)
	}))
	defer server.Close()
	defer func(old string) { hemolithPort = old }(hemolithPort)
	hemolithPort = server.URL[strings.LastIndex(server.URL, ":")+1:]
	for way, want := range map[string]string{"": "one request", "plain": "one request", "client": "the client picks", "quickly": ""} {
		db, err := openHemolith(t.Context(), Config{Settings: "../settings", Options: map[string]string{"feed": way}})
		if want == "" {
			if err == nil {
				t.Errorf("feed=%s was taken", way)
			}
			continue
		}
		if err != nil {
			t.Fatal(err)
		}
		c, _ := db.Client(t.Context())
		got, err := c.FriendFeed(t.Context(), 1)
		if right := (FeedItem{Post: 5, CreatedAt: 9, Author: 7, AuthorName: "Ann", Text: "Hi", Likes: 2}); err != nil || len(got) != 1 || got[0] != right || asked != want {
			t.Errorf("with feed=%q, %s: %+v, %v", way, asked, got, err)
		}
		if says, err := db.Settings(t.Context()); err != nil || !strings.HasPrefix(says["friend_feed"], want) {
			t.Errorf("with feed=%q the results say %q, %v", way, says["friend_feed"], err)
		}
	}
}

func TestHemolithRowsOneAtATime(t *testing.T) {
	read := func(status int, text string) (out []string, err error) {
		err = readRows(strings.NewReader(text), status, func(r hemolithRow) error {
			out = append(out, string(bytes.Join(func() (b [][]byte) {
				for _, v := range r {
					b = append(b, v)
				}
				return
			}(), []byte(" "))))
			return nil
		})
		return
	}
	got, err := read(200, `{"columns":[{"name":"n","type":"int"}],"rows":[[1,"a"],[2,[3,4]]],"changed":0,"complete":true}`)
	if err != nil || !slices.Equal(got, []string{`1 "a"`, "2 [3,4]"}) {
		t.Fatal(got, err)
	}
	if got, err := read(200, `{"columns":[],"rows":[],"changed":0,"complete":true}`); err != nil || len(got) != 0 {
		t.Fatal(got, err)
	}
	// None of these is a whole answer, however many good rows came first.
	for _, c := range []struct {
		status int
		text   string
	}{
		{200, `{"rows":[[1]],"changed":0,"complete":false}`},
		{200, `{"rows":[[1]],"changed":0}`},
		{200, `{"rows":[[1],[2]`},
		{200, `{"rows":[[1]],"complete":true`},
		{200, `{"rows":[[1]],"complete":false,"error":{"code":"time_limit","message":"too long"}}`},
		{400, `{"error":{"code":"syntax","message":"no"}}`},
		{500, `{"rows":[],"complete":true}`},
		{200, ``},
		{200, `[]`},
	} {
		if _, err := read(c.status, c.text); err == nil {
			t.Errorf("status %d with %s passed for a whole answer", c.status, c.text)
		}
	}
	var refused *hemolithError
	if _, err := read(200, `{"rows":[[1]],"complete":false,"error":{"code":"time_limit","message":"too long"}}`); !errors.As(err, &refused) || refused.Code != "time_limit" {
		t.Error(err)
	}
}

func TestAServerThatStopsAnsweringIsNoticed(t *testing.T) {
	if os.Getenv("STOPS_ANSWERING") != "" {
		quiet = 300 * time.Millisecond
		_, _, _, _, err := askPool([]Client{nil}, []PoolRow[int64]{{}, {}}, t.TempDir(), "x", func(Client, PoolRow[int64]) (any, string, error) {
			time.Sleep(10 * time.Second)
			return nil, "", nil
		})
		t.Fatal("it waited", err)
	}
	c := exec.Command(os.Args[0], "-test.run=TestAServerThatStopsAnsweringIsNoticed")
	c.Env = append(os.Environ(), "STOPS_ANSWERING=1")
	began := time.Now()
	out, err := c.CombinedOutput()
	var ended *exec.ExitError
	if !errors.As(err, &ended) || ended.ExitCode() != exitHung || time.Since(began) > 8*time.Second {
		t.Fatalf("%v after %v: %s", err, time.Since(began), out)
	}
}

// The short commands have no limit for each request, so a server that hangs would hold them up until bench.py gave up on them.
func TestAShortCommandEndsWhenTheServerHangs(t *testing.T) {
	if command := os.Getenv("HANGS_IN"); command != "" {
		register(Spec{Name: "hangs"}, func(context.Context, Config) (DB, error) { select {} })
		t.Fatal("it went on", run(command, []string{"-db", "hangs", "-quiet", "0.3"}))
	}
	for _, command := range []string{"settings", "rules", "readback"} {
		ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
		c := exec.CommandContext(ctx, os.Args[0], "-test.run=TestAShortCommandEndsWhenTheServerHangs")
		c.Env = append(os.Environ(), "HANGS_IN="+command)
		out, err := c.CombinedOutput()
		cancel()
		if c.ProcessState.ExitCode() != exitHung || !strings.Contains(string(out), command+": no answer") {
			t.Fatalf("%s: %v: %s", command, err, out)
		}
	}
}

// A server that hangs while it's timed answers nobody. That isn't a slow request, so the timing ends, and there's no figure that only looks slow.
func TestAServerThatIsGoneWhileItIsTimedIsNoticed(t *testing.T) {
	if os.Getenv("GONE") != "" {
		lateAfter, lookFor = 50*time.Millisecond, 100*time.Millisecond
		work := &Work{pool: &Pool{}}
		work.pool.Orders.Rows, work.pool.Reach = make([]Point[int64], 1), make([]PoolRow[int64], 1)
		db := &deaf{}
		workload, early := strings.CutSuffix(os.Getenv("GONE"), " after one answer")
		if early {
			db.early.Store(1)
		}
		b := &Bench{name: "deaf", db: db, work: work, limit: 10 * time.Millisecond}
		_, err := b.burst(context.Background(), workload, 1, 20*time.Millisecond, 1)
		t.Fatal("it went on", err)
	}
	// Each request about friends has a limit of its own, so none of them is ever late
	for _, workload := range []string{"order_by_id", "reachable_3", "reachable_3 after one answer"} {
		c := exec.Command(os.Args[0], "-test.run=TestAServerThatIsGoneWhileItIsTimedIsNoticed")
		c.Env = append(os.Environ(), "GONE="+workload)
		out, err := c.CombinedOutput()
		var ended *exec.ExitError
		if !errors.As(err, &ended) || ended.ExitCode() != exitHung || !strings.Contains(string(out), "the server has stopped answering") {
			t.Fatalf("%s: %v: %s", workload, err, out)
		}
	}
}

func TestPlantedMistakesHappenOnASlowServer(t *testing.T) {
	c := &plantedClient{p: &plantedDB{name: "half-order"}}
	var made []int
	for i := 1; i <= 400; i++ {
		if c.now("half-order", 200) {
			made = append(made, i)
		}
		if c.now("lost-write", 1) {
			t.Fatal("a mistake that wasn't asked for")
		}
	}
	if fmt.Sprint(made) != "[10 200 400]" {
		t.Fatalf("mistakes at %v", made)
	}
}

func TestATableThatFailsStopsTheOthers(t *testing.T) {
	why := errors.New("orders: out_of_time")
	waits := func(ctx context.Context) error {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(20 * time.Second):
			return nil
		}
	}
	began := time.Now()
	fails := func(context.Context) error { return why }
	if err := untilOneFails(context.Background(), []func(context.Context) error{waits, fails, waits}); err != why {
		t.Fatalf("got %v, and not why the first one failed", err)
	}
	if time.Since(began) > 10*time.Second {
		t.Fatal("it waited for the others")
	}
	fine := func(context.Context) error { return nil }
	if err := untilOneFails(context.Background(), []func(context.Context) error{fine, fine}); err != nil {
		t.Fatal(err)
	}
}

func TestStops(t *testing.T) {
	near := func(got, want float64) bool { return math.Abs(got-want) < 0.4 }
	beats := make([]beat, 2)
	told := 0
	finish := watchForStops("no such disk", beats, func(Stop) { told++ })
	pause := func(d time.Duration, client int) {
		time.Sleep(d)
		beats[client].now(time.Now())
	}
	pause(100*time.Millisecond, 0)
	pause(600*time.Millisecond, 1) // too short to count
	pause(600*time.Millisecond, 0) // the first client waited 1.2 s, but the second one got an answer meanwhile
	pause(1500*time.Millisecond, 1)
	time.Sleep(1200 * time.Millisecond) // it ends while nobody gets an answer
	found := finish()
	if len(found) != 2 || told != 2 || !near(found[0].Seconds, 1.5) || !near(found[1].Seconds, 1.2) || found[0].Disk != nil {
		t.Fatalf("found %v, and told of %d", found, told)
	}
	busy := diskCounters{time.Unix(100, 0), 0, 0, 0}.until(diskCounters{time.Unix(102, 0), 4e6, 8e6, time.Second})
	if *busy != (DiskUse{0.5, 2e6, 4e6}) {
		t.Fatalf("the disk's figures are %v", *busy)
	}
}

func TestWrongAnswerStaysWhenTheDiskIsFull(t *testing.T) {
	out := t.TempDir()
	if err := os.Symlink("/dev/full", filepath.Join(out, "order_by_id.jsonl")); err != nil {
		t.Fatal(err)
	}
	_, wrong, first, _, err := askPool([]Client{nil}, []PoolRow[int64]{{N1: 1}}, out, "order_by_id", func(Client, PoolRow[int64]) (any, string, error) {
		return 99, "not what it should be", nil
	})
	if wrong != 1 || first == "" || !errors.Is(err, syscall.ENOSPC) {
		t.Fatalf("%d wrong, the first %q, and the failure is %v", wrong, first, err)
	}
}

func TestWrongAnswerStaysWhenALaterQuestionFails(t *testing.T) {
	rows := []PoolRow[int64]{{N1: 1}, {N1: 2}}
	_, wrong, first, _, err := askPool([]Client{nil}, rows, t.TempDir(), "order_by_id", func(_ Client, r PoolRow[int64]) (any, string, error) {
		if r.N1 == 1 {
			return 99, "not what it should be", nil
		}
		return nil, "", errors.New("connection failed")
	})
	if wrong != 1 || first == "" || err == nil {
		t.Fatalf("%d wrong, the first %q, and the failure is %v", wrong, first, err)
	}
	failed := func(Client, PoolRow[int64]) (any, string, error) {
		return nil, "it says why here too", errors.New("connection failed")
	}
	if _, wrong, _, _, _ = askPool([]Client{nil}, rows, t.TempDir(), "order_by_id", failed); wrong != 0 {
		t.Fatal("a question that got no answer counts as a wrong answer")
	}
}

// asking writes down what it's asked, with a new list for each repeat. Its first few answers can be wrong.
type asking struct {
	DB
	mu    sync.Mutex
	lists [][]int64
	wrong int
	fail  int
}

func (d *asking) Client(context.Context) (Client, error) { return &askingClient{db: d}, nil }

// Retries is what a measurement looks at just before and after each repeat.
func (d *asking) Retries() int64 { d.lists = append(d.lists, nil); return 0 }

type askingClient struct {
	Client
	db *asking
}

func (c *askingClient) OrderByID(_ context.Context, id int64) (Order, bool, error) {
	c.db.mu.Lock()
	defer c.db.mu.Unlock()
	if n := len(c.db.lists); n > 0 {
		c.db.lists[n-1] = append(c.db.lists[n-1], id)
	}
	if c.db.fail--; c.db.fail >= 0 {
		return Order{}, false, errors.New("broken")
	}
	c.db.wrong--
	return Order{}, c.db.wrong >= 0, nil
}

func (c *askingClient) Close() error { return nil }

func manyQuestions() *Work {
	w := &Work{pool: &Pool{}}
	for i := range int64(100_000) {
		w.pool.Orders.Rows = append(w.pool.Orders.Rows, Point[int64]{Q: i}) // none of them is there
	}
	return w
}

// One database may take longer to warm up than another. What they're asked while they're timed has to be the same all the same.
func TestTheQuestionsDontDependOnWarmingUp(t *testing.T) {
	const enough = 50
	ask := func(settling int, warm time.Duration, clients int) (out [][]int64) {
		db := &asking{}
		b := &Bench{db: db, work: manyQuestions()}
		for range settling {
			if _, err := b.settle(t.Context(), "order_by_id", clients, 0); err != nil {
				t.Fatal(err)
			}
		}
		if _, err := b.measure(t.Context(), "order_by_id", clients, 2, warm, 50*time.Millisecond, 4); err != nil {
			t.Fatal(err)
		}
		for _, list := range db.lists {
			if len(list) >= enough {
				out = append(out, list[:enough])
			}
		}
		if len(out) != 2 {
			t.Fatalf("%d repeats with enough questions", len(out))
		}
		return out
	}
	short, long := ask(0, 0, 1), ask(2, 30*time.Millisecond, 1)
	if !slices.Equal(short[0], long[0]) || !slices.Equal(short[1], long[1]) {
		t.Error("the questions changed when it warmed up for longer")
	}
	if slices.Equal(short[0], short[1]) {
		t.Error("two repeats ask the same, so the second only shows what's in memory")
	}
	b := &Bench{}
	seeds := map[uint64]bool{}
	for _, workload := range []string{"order_by_id", "mixed"} {
		for _, what := range []string{"settling", "warming up", "repeat"} {
			for _, n := range []int{1, 8} {
				for number := range 3 {
					seeds[b.seedFor(workload, what, n, number)] = true
				}
			}
		}
	}
	if len(seeds) != 2*3*2*3 {
		t.Errorf("only %d different seeds", len(seeds))
	}
}

func TestTheSampleDoesntChangeTheQuestions(t *testing.T) {
	w := newWorker(&Work{prices: make([]int64, 8), customers: 9}, writes{}, 0, 1, 3)
	same := newWorker(&Work{prices: make([]int64, 8), customers: 9}, writes{}, 0, 1, 3)
	w.ledger.Sample, w.ledger.seen = make([]savedOrder, 200), 200
	for range 5 {
		for _, w := range []*Worker{w, same} {
			if wrong, err := w.ask(t.Context(), "insert_order", false); wrong != "" || err != nil {
				t.Fatal(wrong, err)
			}
		}
	}
	if w.r.Int64() != same.r.Int64() {
		t.Error("a full sample changed what's asked next")
	}
}

type writes struct{ Client }

func (writes) InsertOrder(context.Context, Order) error { return nil }

// A wrong answer or a failure before the timing says as much about a database as one during it.
func TestWhatGoesWrongWhileWarmingUpCounts(t *testing.T) {
	db := &asking{wrong: 1}
	m, err := (&Bench{db: db, work: manyQuestions()}).measure(t.Context(), "order_by_id", 1, 1, 10*time.Millisecond, 10*time.Millisecond, 4)
	if err != nil || m.Warming.Wrong != 1 || len(m.Warming.Examples) != 1 || m.Warming.Requests < 2 || m.Wrong != 0 {
		t.Errorf("one wrong answer just before the timing: %+v, %v", m.Warming, err)
	}
	defer func(f *os.File) { os.Stdin = f }(os.Stdin)
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "go"), []byte("GO 0\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	os.Stdin, _ = os.Open(filepath.Join(dir, "go"))
	if err := timeAll(t.Context(), &Bench{db: &asking{wrong: 1, fail: 2}, work: manyQuestions()}, []string{"order_by_id"}, []int{1, 2}, 1, 0, 0.01, 0, dir, "", 4); err != nil {
		t.Fatal(err)
	}
	var found []Measurement
	raw, _ := os.ReadFile(filepath.Join(dir, "measurements.json"))
	if err := json.Unmarshal(raw, &found); err != nil || len(found) != 2 {
		t.Fatal(len(found), err)
	}
	for _, m := range found {
		if w := m.Warming; w.Wrong != 1 || w.Errors != 2 || w.Timeouts != 0 || len(w.Examples) != 3 || w.Requests < 3 || m.Wrong+m.Errors != 0 {
			t.Errorf("one wrong answer and two failures while settling: %+v with %d clients", w, m.Clients)
		}
	}
}

// steady answers everything, at the same speed for as long as it's asked.
type steady struct{ noopDB }

type steadyClient struct{ noopClient }

func (d steady) Client(context.Context) (Client, error) { return steadyClient{noopClient{d.b}}, nil }

func (c steadyClient) DeleteOrder(context.Context, int64) (bool, error) {
	time.Sleep(20 * time.Millisecond)
	return true, nil
}

// A quick database, or one that warms up for long, could otherwise delete everything before it's timed.
func TestWarmingUpLeavesOrdersToDelete(t *testing.T) {
	for workload, all := range map[string]int64{"mixed": 500, "delete_order": 1000} {
		first := []int32{0}
		pool := &Pool{Orders: Points[int64]{make([]Point[int64], 1), first}, Customers: Points[string]{make([]Point[string], 1), first}, CustOrders: Points[int64]{make([]Point[int64], 1), first}}
		work := &Work{pool: pool, prices: make([]int64, 8), customers: 9, orders: 1000, lastStatus: make([]uint8, 1001)}
		for id := range work.orders {
			work.mixedOrders = append(work.mixedOrders, id+1)
		}
		b := &Bench{db: steady{noopDB{&answerBook{prices: work.prices}}}, work: work}
		if _, err := b.settle(t.Context(), workload, 4, 20*time.Second); err != nil {
			t.Fatal(err)
		}
		stop := int64(leaveToTime[workload] * float64(all))
		if left, had := work.toDelete(workload); had != all || left >= stop || left < stop-250 { // it looks once a second, and they delete 200 in that time
			t.Errorf("%s: after warming up, %d of %d are left", workload, left, had)
		}
		m, err := b.measure(t.Context(), workload, 1, 1, 0, 50*time.Millisecond, 4)
		if left, _ := work.toDelete(workload); err != nil || len(m.Repeats) != 1 || !slices.Equal(m.ToDelete, []int64{left, all}) || left == 0 {
			t.Errorf("%s: it says %v, and %d of %d are left, %v", workload, m.ToDelete, left, all, err)
		}
	}
	m, err := (&Bench{db: &asking{}, work: manyQuestions()}).measure(t.Context(), "order_by_id", 1, 1, 0, time.Millisecond, 4)
	if err != nil || m.ToDelete != nil {
		t.Errorf("a read has %v to delete, %v", m.ToDelete, err)
	}
}

func TestHowManyOrdersThereWere(t *testing.T) {
	for warm, right := range map[time.Duration]func(int64) bool{0: func(n int64) bool { return n == 153 }, 20 * time.Millisecond: func(n int64) bool { return n > 100 && n < 153 }} {
		b := &Bench{db: &deaf{}, work: &Work{pool: &Pool{}, orders: 150}, limit: time.Second, ledger: Ledger{Orders: 5, Deleted: []int64{1, 2}}}
		m, err := b.measure(t.Context(), "delete_order", 1, 1, warm, 10*time.Millisecond, 4)
		if err != nil || !right(m.Orders) {
			t.Errorf("after warming up for %v: %d orders, %v", warm, m.Orders, err)
		}
	}
	work := manyQuestions()
	work.orders = 9
	m, err := (&Bench{db: &asking{}, work: work}).measure(t.Context(), "order_by_id", 1, 1, 0, 10*time.Millisecond, 4)
	if err != nil || m.Orders != 0 {
		t.Errorf("a read has %d orders beside it, %v", m.Orders, err)
	}
}

func TestPostgresTakesNothingFromTheEnvironment(t *testing.T) {
	for name, value := range map[string]string{"PGOPTIONS": "-c synchronous_commit=off", "PGAPPNAME": "x", "PGTZ": "UTC", "PGCONNECT_TIMEOUT": "9"} {
		t.Setenv(name, value)
	}
	db, err := openPostgres(t.Context(), Config{Settings: "../settings", Options: map[string]string{"isolation": "serializable"}})
	if err != nil {
		t.Fatal(err)
	}
	c, err := db.(*pgDB).config()
	if err != nil || len(c.RuntimeParams) != 1 || c.RuntimeParams["default_transaction_isolation"] != "serializable" || c.ConnectTimeout == 9*time.Second {
		t.Errorf("it would run with %v and wait for %v, %v", c.RuntimeParams, c.ConnectTimeout, err)
	}
}

// An answer that isn't one mustn't pass for "nobody is within three steps", and not for a request that failed either.
func TestReachableNeedsItsRow(t *testing.T) {
	var rows string
	var first atomic.Bool // whether only the first answer is like that
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set(requestName, r.Header.Get(requestName))
		says := rows
		if first.Load() {
			rows = "[0]"
		}
		fmt.Fprintf(w, `{"rows": [%s], "complete": true}`, says)
	}))
	defer server.Close()
	defer func(old string) { hemolithPort = old }(hemolithPort)
	hemolithPort = server.URL[strings.LastIndex(server.URL, ":")+1:]
	db, err := openHemolith(t.Context(), Config{Settings: "../settings"})
	if err != nil {
		t.Fatal(err)
	}
	c, _ := db.Client(t.Context())
	work := &Work{pool: &Pool{Reach: []PoolRow[int64]{{Found: true}}}} // the right answer is 0
	for _, x := range []struct {
		rows string
		n    int64
		bad  bool
	}{{"[0]", 0, false}, {"[7]", 7, false}, {"", 0, true}, {"[0], [0]", 0, true}, {"[null]", 0, true}, {`["0"]`, 0, true}, {"[0, 0]", 0, true}} {
		rows = x.rows
		if n, err := c.Reachable3(t.Context(), 1); errors.Is(err, errBadAnswer) != x.bad || !x.bad && (err != nil || n != x.n) {
			t.Errorf("for the rows %q it says %d, %v", rows, n, err)
		}
		if !x.bad {
			continue
		}
		first.Store(true)
		m, err := (&Bench{db: db, work: work, limit: time.Second}).measure(t.Context(), "reachable_3", 1, 1, 10*time.Millisecond, 10*time.Millisecond, 4)
		if err != nil || m.Warming.Wrong != 1 || m.Warming.Errors+m.Errors+m.Wrong != 0 {
			t.Errorf("one answer with the rows %q just before the timing: %+v, %v", x.rows, m, err)
		}
		first.Store(false)
	}
}

func TestHemolithDoesntSayWhetherAWriteHappened(t *testing.T) {
	var says string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set(requestName, r.Header.Get(requestName))
		fmt.Fprint(w, says)
	}))
	defer server.Close()
	defer func(old string) { hemolithPort = old }(hemolithPort)
	hemolithPort = server.URL[strings.LastIndex(server.URL, ":")+1:]
	db, err := openHemolith(t.Context(), Config{Settings: "../settings"})
	if err != nil {
		t.Fatal(err)
	}
	c, _ := db.Client(t.Context())
	for more, unknown := range map[string]bool{"": true, `, "maybe_done": true`: true, `, "maybe_done": false`: false} {
		says = `{"error": {"code": "broken", "message": "no"` + more + `}}`
		if err := c.InsertOrder(t.Context(), Order{ID: 1}); err == nil || errors.Is(err, errUnknown) != unknown {
			t.Errorf("after %s: %v", says, err)
		}
	}
}

func TestPostgresAnswersThatArentOnes(t *testing.T) {
	for _, err := range []error{pgx.ErrNoRows, pgx.ErrTooManyRows, pgx.ScanArgError{Err: errors.New("cannot scan NULL into *int64")}} {
		if wrong, left := orWrong("", orBad(fmt.Errorf("asking: %w", err))); wrong == "" || left != nil {
			t.Errorf("%v isn't a wrong answer but %q, %v", err, wrong, left)
		}
	}
	if gone := errors.New("the connection is closed"); orBad(gone) != gone || orBad(nil) != nil {
		t.Error("a failure passes for a wrong answer")
	}
}

// shop keeps the stock and the lines of new orders, as a database does.
type shop struct {
	DB
	left  map[int64]int64
	lines [][5]int64
	work  *Work
}

type till struct {
	Client
	*shop
}

func (s till) PlaceOrder(_ context.Context, o Order, items []Item) (total int64, ok bool, err error) {
	if slices.ContainsFunc(items, func(i Item) bool { return i.Quantity > maxStock }) {
		return 0, false, nil
	}
	for i, it := range items {
		s.left[it.Product] -= it.Quantity
		s.lines = append(s.lines, [5]int64{o.ID, int64(i + 1), it.Product, it.Quantity, s.work.prices[it.Product]})
		total += it.Quantity * s.work.prices[it.Product]
	}
	return total, true, nil
}

func (s *shop) Rows(_ context.Context, stock func(_, _ int64), line func(_, _, _, _, _ int64)) error {
	for product, n := range s.left {
		stock(product, n)
	}
	for _, l := range s.lines {
		line(l[0], l[1], l[2], l[3], l[4])
	}
	return nil
}

// Each of these mistakes leaves every count and every sum as it should be.
func TestRowsNoticeWhatSumsCannot(t *testing.T) {
	work := &Work{prices: []int64{0, 10, 10, 30, 40, 50, 60, 70}, customers: 9}
	s := &shop{left: map[int64]int64{}, work: work}
	want := map[string]int64{}
	for p := range int64(7) {
		s.left[p+1] = 1000 * (p + 1)
		want[fmt.Sprintf("stock of %d", p+1)] = 1000 * (p + 1)
	}
	w := newWorker(work, till{shop: s}, 0, 1, 3)
	for range 300 {
		if wrong, err := w.ask(t.Context(), "place_order", false); wrong != "" || err != nil {
			t.Fatal(wrong, err)
		}
	}
	for product, n := range w.ledger.Taken {
		want[fmt.Sprintf("stock of %d", product)] -= n
	}
	want["line_marks"] = w.ledger.LineMarks
	compare := func(what string, off ...string) {
		t.Helper()
		got, err := rowsOf(t.Context(), s)
		if err != nil || len(got) != len(want) {
			t.Fatal(got, err)
		}
		for name, n := range want {
			if (got[name] != n) != slices.Contains(off, name) {
				t.Errorf("%s: %s is %d, expected %d", what, name, got[name], n)
			}
		}
	}
	compare("nothing wrong")
	slices.Reverse(s.lines)
	compare("in another order")
	s.left[3], s.left[4] = s.left[3]-1, s.left[4]+1
	compare("the stock of another product", "stock of 3", "stock of 4")
	s.left[3], s.left[4] = s.left[3]+1, s.left[4]-1
	for i := range 5 { // two lines swap one value: the order, the number, the product, the quantity or the price
		a, b := &s.lines[0], &s.lines[0]
		for j := range s.lines {
			if s.lines[j][i] != a[i] {
				b = &s.lines[j]
			}
		}
		a[i], b[i] = b[i], a[i]
		compare(fmt.Sprintf("value %d of two lines", i), "line_marks")
		a[i], b[i] = b[i], a[i]
	}
	compare("nothing wrong again")
}

// TestTwoWrongLinesDontCancelOut puts one wrong bit in one value of a line, for many lines. The sum of the marks is right again if one of them adds what
// another takes away. With a simple hash that multiplies and shifts, 30 pairs of these do.
func TestTwoWrongLinesDontCancelOut(t *testing.T) {
	type wrong struct {
		line [5]int64
		bit  int
	}
	of := func(l [5]int64) int64 { return mark(l[0], l[1], l[2], l[3], l[4]) }
	seen := map[int64]wrong{}
	for n := range int64(10_000) {
		line := [5]int64{newOrderBase + n/3, n%3 + 1, n*7919%50_000 + 1, n%5 + 1, 100 + n*3137%99_900}
		for i := range line {
			for bit := range 12 {
				w := wrong{line, bit}
				w.line[i] ^= 1 << bit
				off := of(w.line) - of(line)
				if other, there := seen[-off]; there {
					t.Fatalf("these two wrong lines cancel each other out: %v and %v", other, w)
				}
				seen[off] = w
			}
		}
	}
}
