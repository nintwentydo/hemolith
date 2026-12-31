package main

import (
	"bufio"
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: driver spec|gen|wait|load|totals|changes|marks|settings|ask|rules|commits|time|readback|stub [flags]")
		os.Exit(2)
	}
	debug.SetGCPercent(400)
	if err := run(os.Args[1], os.Args[2:]); err != nil {
		fmt.Fprintln(os.Stderr, "driver "+os.Args[1]+": "+err.Error())
		os.Exit(1)
	}
}

type options map[string]string

func (o options) String() string { return "" }
func (o options) Set(s string) error {
	k, v, ok := strings.Cut(s, "=")
	if !ok {
		return fmt.Errorf("expected name=value")
	}
	o[k] = v
	return nil
}

func printJSON(v any) error {
	e := json.NewEncoder(os.Stdout)
	e.SetIndent("", "  ")
	return e.Encode(v)
}

func writeJSON(path string, v any) error {
	b, err := json.MarshalIndent(v, "", " ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, b, 0o644)
}

func run(command string, args []string) error {
	fs := flag.NewFlagSet(command, flag.ExitOnError)
	opts := options{}
	var (
		db        = fs.String("db", "", "which database")
		data      = fs.String("data", "", "the database's folder")
		csv       = fs.String("csv", "", "folder of CSV files")
		pool      = fs.String("pool", "", "folder of questions and expected answers")
		settings  = fs.String("settings", "", "bench/settings")
		out       = fs.String("out", "", "where to write")
		size      = fs.String("size", "small", "tiny, small or large")
		seed      = fs.Uint64("seed", 20261230, "random seed")
		workloads = fs.String("workloads", "", "comma-separated workloads")
		clients   = fs.String("clients", "1,8,32", "comma-separated client counts")
		repeats   = fs.Int("repeats", 3, "repeats")
		seconds   = fs.Float64("seconds", 3, "length of each repeat")
		warm      = fs.Float64("warm", 1.5, "seconds to warm up before each set of repeats")
		settleFor = fs.Float64("settle", 10, "most seconds to spend settling each workload before the lock")
		limit     = fs.Float64("limit", 10, "seconds before a slow request counts as failed")
		cgroup    = fs.String("cgroup", "", "the database container's cgroup folder")
		disk      = fs.String("disk", "", "major:minor of the disk")
		cores     = fs.String("cores", "", "the timing cores, such as 24,25,26")
		own       = fs.String("client-cores", "", "the ones among them that only the client uses")
		count     = fs.Int("n", 200, "how many writes")
		ledger    = fs.String("ledger", "", "ledger file")
		plant     = fs.String("plant", "", "a mistake to make on purpose")
		silent    = fs.Float64("quiet", quiet.Seconds(), "seconds without any answer, while loading or asking everything, before the server counts as hung. The settings, the rules and reading back get as long for all they do")
	)
	fs.Var(opts, "opt", "name=value for the adapter; can repeat")
	if err := fs.Parse(args); err != nil {
		return err
	}
	ctx := context.Background()
	quiet = time.Duration(*silent * float64(time.Second))

	switch command {
	case "spec":
		var specs []Spec
		for _, n := range adapterNames() {
			specs = append(specs, adapters[n].spec)
		}
		return printJSON(map[string]any{"databases": specs, "workloads": workloadNames, "writes": filter(workloadNames, isWrite)})
	case "gen":
		return generate(*out, *size, *seed)
	case "stub":
		return serveStub(*pool)
	}

	counts, err := numbers(*clients)
	if err != nil {
		return err
	}
	if command == "settings" || command == "rules" || command == "readback" { // these only do a few quick things
		defer new(answers).watch(command)()
	}
	d, err := openDB(ctx, *db, Config{DataDir: *data, PoolDir: *pool, Settings: *settings, Options: opts, Clients: counts[len(counts)-1], Disk: *disk})
	if err != nil {
		return err
	}
	defer d.Close()
	embedded := adapters[*db].spec.Embedded
	if embedded { // Go's memory comes out of the database's 3 GB, so don't let it pile up
		debug.SetGCPercent(100)
		debug.SetMemoryLimit(512 << 20)
	}
	if *plant != "" {
		if d, err = plantMistake(ctx, d, *plant); err != nil {
			return err
		}
	}

	switch command {
	case "wait":
		var err error
		for end := time.Now().Add(time.Duration(*seconds) * time.Second); time.Now().Before(end); time.Sleep(100 * time.Millisecond) {
			// A server that hangs can take the connection and then say nothing.
			probe, cancel := context.WithTimeout(ctx, 10*time.Second)
			_, err = d.Settings(probe)
			cancel()
			if err == nil {
				return nil
			}
		}
		return fmt.Errorf("not ready: %w", err)
	case "load":
		if err := d.Load(ctx, *csv); err != nil {
			return err
		}
		if d, ok := d.(interface{ LoadStops() []Stop }); ok {
			return printJSON(map[string]any{"stops": d.LoadStops()})
		}
		return nil
	case "totals", "changes":
		count := d.Totals
		if command == "changes" {
			count = d.Changes
		}
		t, err := count(ctx)
		if err != nil {
			return err
		}
		return printJSON(t)
	case "marks":
		m, err := marksOf(ctx, d)
		if err != nil {
			return err
		}
		return printJSON(m)
	case "settings":
		s, err := d.Settings(ctx)
		if err != nil {
			return err
		}
		return printJSON(s)
	case "ask":
		return askEverything(ctx, d, *pool, *out, *workloads, counts[0])
	case "rules":
		work, err := loadWork(*pool)
		if err != nil {
			return err
		}
		tried, problems, err := checkRules(ctx, d, work)
		if err != nil {
			return err
		}
		return printJSON(map[string]any{"tried": tried, "problems": problems})
	case "commits":
		return commits(ctx, d, *pool, *count)
	case "readback":
		raw, err := os.ReadFile(*ledger)
		if err != nil {
			return err
		}
		var l Ledger
		if err := json.Unmarshal(raw, &l); err != nil {
			return err
		}
		var connections []Client
		for range 8 {
			c, err := d.Client(ctx)
			if err != nil {
				return err
			}
			defer c.Close()
			connections = append(connections, c)
		}
		checked, problems, err := readBack(ctx, connections, &l)
		if err != nil {
			return err
		}
		return printJSON(map[string]any{"checked": checked, "wrong": len(problems), "examples": problems[:min(5, len(problems))]})
	case "time":
		work, err := loadWork(*pool)
		if err != nil {
			return err
		}
		watched, clients := coreNames(*cores), coreNames(*own)
		// We settle on the quiet cores and get moved to the timing cores later, so count those. Go would count the cores it started on.
		mine := clients
		if embedded {
			mine = watched
		}
		if len(mine) == 0 {
			return fmt.Errorf("say which cores the client will be timed on")
		}
		runtime.GOMAXPROCS(len(mine))
		b := &Bench{name: *db, db: d, work: work, meter: meter{embedded, *cgroup, *disk, watched, clients}, seed: *seed,
			limit: time.Duration(*limit * float64(time.Second))}
		return timeAll(ctx, b, strings.Split(*workloads, ","), counts, *repeats, *warm, *seconds, *settleFor, *out, *plant, len(mine))
	}
	return fmt.Errorf("unknown command")
}

func coreNames(list string) map[string]bool {
	out := map[string]bool{}
	for _, c := range strings.Split(list, ",") {
		if c != "" {
			out["cpu"+c] = true
		}
	}
	return out
}

func filter(in []string, keep func(string) bool) (out []string) {
	for _, s := range in {
		if keep(s) {
			out = append(out, s)
		}
	}
	return
}

func numbers(s string) (out []int, err error) {
	for _, p := range strings.Split(s, ",") {
		n, err := strconv.Atoi(p)
		if err != nil || n < 1 {
			return nil, fmt.Errorf("bad number %q", p)
		}
		out = append(out, n)
	}
	return out, nil
}

// timeAll settles, says READY, waits for "GO" and some spare seconds, times everything, and says DONE.
// bench.py holds the timing lock and moves the containers between GO and DONE.
func timeAll(ctx context.Context, b *Bench, workloads []string, counts []int, repeats int, warm, seconds, settleFor float64, out, plant string, cores int) error {
	secs := func(s float64) time.Duration { return time.Duration(s * float64(time.Second)) }
	const settlers = 32 // many clients warm it up the fastest, and every run has to warm up the same way
	if _, err := b.connect(ctx, max(settlers, slices.Max(counts))); err != nil {
		return err
	}
	warmed := map[string]*settled{}
	var mem runtime.MemStats
	runtime.GC()
	runtime.ReadMemStats(&mem) // the questions and answers are nearly all of this
	for _, w := range workloads {
		var err error
		if warmed[w], err = b.settle(ctx, w, settlers, secs(settleFor)); err != nil {
			return fmt.Errorf("settling %s: %w", w, err)
		}
	}
	runtime.GC()
	stdin := bufio.NewReader(os.Stdin)
	fmt.Println("READY")
	line, err := stdin.ReadString('\n')
	word, spare, _ := strings.Cut(strings.TrimSpace(line), " ")
	if err != nil || word != "GO" {
		return fmt.Errorf("told to stop: %q %v", line, err)
	}
	if spare != "" { // seconds we may use to repeat what a freeze spoiled
		s, err := strconv.ParseFloat(spare, 64)
		if err != nil {
			return err
		}
		b.spare = secs(s)
	}
	if plant == "busy-client" {
		stop := burn(cores)
		defer stop()
	}
	var results []*Measurement
	for _, w := range workloads {
		var flush *Flush
		if isWrite(w) {
			if flush, err = flushTime(out); err != nil {
				return err
			}
		}
		for _, n := range counts {
			m, err := b.measure(ctx, w, n, repeats, secs(warm), secs(seconds), cores)
			if err != nil {
				return fmt.Errorf("%s with %d clients: %w", w, n, err)
			}
			m.Settling, m.SettlingStops, m.PoolBytes, m.Flush = warmed[w].stretches, warmed[w].stops, int64(mem.HeapAlloc), flush
			m.blame(warmed[w].wrong) // a database that got something wrong while it warmed up isn't to be trusted afterwards
			results = append(results, m)
			fmt.Printf("RESULT %s %d clients: %.0f/s, p50 %.0f us, p99 %.0f us, wrong %d, errors %d\n", w, n, median(m.Repeats), m.P50, m.P99, m.Wrong, m.Errors)
			if m.StoppedEarly {
				break
			}
		}
	}
	fmt.Println("DONE")
	if err := writeJSON(filepath.Join(out, "measurements.json"), results); err != nil {
		return err
	}
	if err := writeJSON(filepath.Join(out, "ledger.json"), b.ledger); err != nil {
		return err
	}
	// bench.py closes this when it has read how much memory we used. A container that has ended has nothing left to read.
	_, err = io.Copy(io.Discard, stdin)
	return err
}

func median(rs []Repeat) float64 {
	v := make([]float64, 0, len(rs))
	for _, r := range rs {
		v = append(v, r.PerSecond)
	}
	if len(v) == 0 {
		return 0
	}
	sortFloats(v)
	if n := len(v); n%2 == 0 {
		return (v[n/2-1] + v[n/2]) / 2
	}
	return v[len(v)/2]
}

func sortFloats(v []float64) {
	for i := range v {
		for j := i; j > 0 && v[j] < v[j-1]; j-- {
			v[j], v[j-1] = v[j-1], v[j]
		}
	}
}

func burn(cores int) (stop func()) {
	done := make(chan struct{})
	for range cores {
		go func() {
			for x := uint64(1); ; x = x*6364136223846793005 + 1 {
				if x&0xfffff == 0 {
					select {
					case <-done:
						return
					default:
					}
				}
			}
		}()
	}
	return func() { close(done) }
}

// commits makes n single-row writes with one client, one after another, and reports how many the database said it saved.
// It prints BEGIN and END so the flush counter knows which system calls to count.
func commits(ctx context.Context, d DB, pool string, n int) error {
	work, err := loadWork(pool)
	if err != nil {
		return err
	}
	c, err := d.Client(ctx)
	if err != nil {
		return err
	}
	defer c.Close()
	w := newWorker(work, c, 0, 1, 7)
	kinds := []string{"insert_order", "place_order", "update_order", "delete_order"}
	for _, k := range kinds { // so nothing is being prepared or compiled while we count
		for range 20 {
			if _, err := w.ask(ctx, k, true); err != nil {
				return err
			}
		}
	}
	stdin := bufio.NewReader(os.Stdin)
	fmt.Println("BEGIN")
	if _, err := stdin.ReadString('\n'); err != nil {
		return err
	}
	saved := map[string]int64{}
	for _, k := range kinds {
		refused := w.ledger.Refused
		for range n {
			// The mixed rules keep the orders to update apart from the orders to delete.
			wrong, err := w.ask(ctx, k, true)
			if err != nil {
				return fmt.Errorf("%s: %w", k, err)
			}
			if wrong != "" {
				return fmt.Errorf("%s: %s", k, wrong)
			}
			saved[k]++
		}
		saved[k] -= w.ledger.Refused - refused // a refused order saves nothing
	}
	if err := json.NewEncoder(os.Stdout).Encode(saved); err != nil {
		return err
	}
	fmt.Println("END")
	return nil
}

// askEverything asks every question in the pool once and writes the answers for oracle.py to check.
func askEverything(ctx context.Context, d DB, pool, out, only string, clients int) error {
	p, err := loadPool(pool)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(out, 0o755); err != nil {
		return err
	}
	cs := make([]Client, clients)
	for i := range cs {
		if cs[i], err = d.Client(ctx); err != nil {
			return err
		}
		defer cs[i].Close()
	}
	wrongTotal := 0
	want := func(w string) bool { return only == "" || strings.Contains(","+only+",", ","+w+",") }
	report := func(w string, n, wrong int, first string, took time.Duration, err error) error {
		wrongTotal += wrong // also when a later question failed: a wrong answer says something about the whole database
		if err != nil {
			if wrong > 0 {
				fmt.Printf("  %-22s %d wrong before it failed %s\n", w, wrong, first)
			}
			return fmt.Errorf("%s: %w", w, err)
		}
		fmt.Printf("  %-22s %6d asked, %d wrong, %.1f s %s\n", w, n, wrong, took.Seconds(), first)
		return nil
	}
	type step struct {
		name string
		do   func() (int, int, string, time.Duration, error)
	}
	steps := []step{
		{"order_by_id", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Orders.Rows, out, "order_by_id", func(c Client, q Point[int64]) (any, string, error) {
				a, ok, err := c.OrderByID(ctx, q.Q)
				return maybe(ok, []any{a.ID, a.Customer, a.PlacedAt, a.Status, a.Total, a.Note}), checkPoint(q, a, ok, sumOrder), err
			})
		}},
		{"customer_by_email", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Customers.Rows, out, "customer_by_email", func(c Client, q Point[string]) (any, string, error) {
				a, ok, err := c.CustomerByEmail(ctx, q.Q)
				return maybe(ok, []any{a.ID, a.Email, a.Name, a.City, a.Joined, a.Note}), checkPoint(q, a, ok, sumCustomer), err
			})
		}},
		{"customer_orders", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.CustOrders.Rows, out, "customer_orders", func(c Client, q Point[int64]) (any, string, error) {
				a, ok, err := c.CustomerOrders(ctx, q.Q)
				rows := make([][]any, 0, 10)
				for _, o := range a.Orders {
					rows = append(rows, []any{o.ID, o.PlacedAt, o.Status, o.Total})
				}
				return maybe(ok, []any{a.Name, rows}), checkPoint(q, a, ok, sumCustomerOrders), err
			})
		}},
		{"products_by_category", func() (int, int, string, time.Duration, error) {
			return askPool(cs[:1], p.Categories, out, "products_by_category", func(c Client, q PoolRow[[]Category]) (any, string, error) {
				a, err := c.ProductsByCategory(ctx)
				rows := make([][]any, 0, len(a))
				for _, g := range a {
					rows = append(rows, []any{g.Name, g.Products, g.Stock, g.Lowest, g.Highest})
				}
				return rows, checkList(q, a), err
			})
		}},
		{"friends_of_friends", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Suggest, out, "friends_of_friends", func(c Client, q PoolRow[[]Suggestion]) (any, string, error) {
				a, err := c.FriendsOfFriends(ctx, q.N1)
				rows := make([][]any, 0, len(a))
				for _, s := range a {
					rows = append(rows, []any{s.Person, s.Shared})
				}
				return rows, checkList(q, a), err
			})
		}},
		{"reachable_3", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Reach, out, "reachable_3", func(c Client, q PoolRow[int64]) (any, string, error) {
				a, err := c.Reachable3(ctx, q.N1)
				return a, checkRow(q, a, true), err
			})
		}},
		{"shortest_route", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Route, out, "shortest_route", func(c Client, q PoolRow[int64]) (any, string, error) {
				a, err := c.ShortestRoute(ctx, q.N1, q.N2)
				return maybe(a != nil, a), checkRoute(q, a), err
			})
		}},
		{"filtered_route", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Filtered, out, "filtered_route", func(c Client, q PoolRow[int64]) (any, string, error) {
				a, err := c.FilteredRoute(ctx, q.N1, q.N2, q.N3)
				return maybe(a != nil, a), checkRoute(q, a), err
			})
		}},
		{"friend_feed", func() (int, int, string, time.Duration, error) {
			return askPool(cs, p.Feed, out, "friend_feed", func(c Client, q PoolRow[[]FeedItem]) (any, string, error) {
				a, err := c.FriendFeed(ctx, q.N1)
				rows := make([][]any, 0, len(a))
				for _, f := range a {
					rows = append(rows, []any{f.Post, f.CreatedAt, f.Author, f.AuthorName, f.Text, f.Likes})
				}
				return rows, checkList(q, a), err
			})
		}},
	}
	for _, name := range strings.Split(only, ",") {
		if only != "" && !slices.ContainsFunc(steps, func(s step) bool { return s.name == name }) {
			return fmt.Errorf("%q isn't a question we have answers for", name)
		}
	}
	// A workload that the database can't do says nothing about the others, so ask those too. bench.py reads these lines.
	var failed []string
	for _, s := range steps {
		if !want(s.name) {
			continue
		}
		n, wrong, first, took, err := s.do()
		if err := report(s.name, n, wrong, first, took, err); err != nil {
			fmt.Printf("CAN'T %s\n", strings.ReplaceAll(err.Error(), "\n", " "))
			failed = append(failed, s.name)
			if err := os.Remove(filepath.Join(out, s.name+".jsonl")); err != nil { // half of the answers would look like all of them
				return err
			}
		}
	}
	switch {
	case wrongTotal > 0:
		return fmt.Errorf("%d wrong answers", wrongTotal)
	case len(failed) > 0:
		return fmt.Errorf("%s couldn't be answered", strings.Join(failed, ", "))
	}
	return nil
}

// quiet is the longest a server may leave all of our requests without an answer, outside the timed parts, which have a limit of their own.
// The slowest single answer we know of is a minute. A server that hangs would otherwise hold everything up for the night.
var quiet = 5 * time.Minute

// answers notes when the last answer came, so that a server that has stopped answering is noticed.
type answers struct{ last atomic.Int64 }

func (a *answers) came() { a.last.Store(time.Now().UnixNano()) }

// watch ends this program if no answer comes for too long. Some requests can't be given up on any other way. Call what it returns when done.
func (a *answers) watch(what string) (stop func()) {
	a.came()
	done := make(chan struct{})
	go func() {
		for {
			select {
			case <-done:
				return
			case <-time.After(quiet / 20):
			}
			if since := time.Since(time.Unix(0, a.last.Load())); since > quiet {
				fmt.Fprintf(os.Stderr, "%s: no answer for %.0f s, so the server has stopped answering\n", what, since.Seconds())
				os.Exit(exitHung)
			}
		}
	}()
	return func() { close(done) }
}

// exitHung is how this program ends when the server has stopped answering. bench.py knows it.
const exitHung = 3

func maybe(ok bool, v any) any {
	if !ok {
		return nil
	}
	return v
}

func askPool[R interface{ question(string) []any }](cs []Client, rows []R, out, name string, ask func(Client, R) (any, string, error)) (int, int, string, time.Duration, error) {
	fail := func(err error) (int, int, string, time.Duration, error) { return 0, 0, "", 0, err }
	start := time.Now()
	f, err := os.Create(filepath.Join(out, name+".jsonl"))
	if err != nil {
		return fail(err)
	}
	defer f.Close()
	file := bufio.NewWriterSize(f, 1<<20)
	var mu sync.Mutex
	var firstErr error
	wrong, first := 0, ""
	var heard answers
	defer heard.watch(name)()
	// A block at a time, so a million answers are never all in memory.
	for from := 0; from < len(rows); from += askBlock {
		block := rows[from:min(from+askBlock, len(rows))]
		lines := make([][]byte, len(block))
		var next atomic.Int64
		var wg sync.WaitGroup
		for _, c := range cs {
			wg.Go(func() {
				for j := int(next.Add(1)) - 1; j < len(block); j = int(next.Add(1)) - 1 {
					a, bad, err := ask(c, block[j])
					heard.came()
					if err != nil || bad != "" { // with an error there's no answer that could be wrong
						mu.Lock()
						if err != nil && firstErr == nil {
							firstErr = fmt.Errorf("question %d: %w", from+j+1, err)
						}
						if err == nil && bad != "" {
							if wrong++; first == "" {
								first = bad
							}
						}
						stop := firstErr != nil
						mu.Unlock()
						if stop {
							return
						}
					}
					lines[j] = answerLine(block[j].question(name), a)
				}
			})
		}
		wg.Wait()
		if firstErr != nil {
			return 0, wrong, first, 0, firstErr
		}
		for _, l := range lines {
			file.Write(l) // Flush reports any error
		}
	}
	if err := file.Flush(); err != nil {
		return 0, wrong, first, 0, err
	}
	return len(rows), wrong, first, time.Since(start), nil
}

const askBlock = 20_000

func (r PoolRow[A]) question(name string) []any {
	switch name {
	case "customer_by_email":
		return []any{r.S}
	case "products_by_category":
		return []any{}
	case "shortest_route":
		return []any{r.N1, r.N2}
	case "filtered_route":
		return []any{r.N1, r.N2, r.N3}
	}
	return []any{r.N1}
}

func answerLine(q []any, a any) []byte {
	b, err := json.Marshal(map[string]any{"q": q, "a": a})
	if err != nil {
		panic(err)
	}
	return append(b, '\n')
}
