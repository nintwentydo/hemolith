package main

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

var hemolithPort = port(17654)

const hemolithDatabase = "bench"

func init() {
	register(Spec{
		Name: "hemolith", Label: "Hemolith", IsDatabase: true,
		Image:   "debian@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979",
		Program: "hemolith.program.main", PasswordFile: "password", StartClearsLog: true,
		// `setup` makes up the admin's password and prints it once.
		Prepare: []Step{{Entrypoint: "sh", Args: []string{"-c",
			"/program setup /data/server bench > /data/password && /program create-database /data/server bench"}}},
		Entrypoint: "/program",
		// 2 GB of the 3 GB for pages, as Hemolith keeps its own instead of leaving it to Linux. The other limits only make room for adding
		// everything up after a run, which goes through every row in one request.
		//
		// Why 256 MB of log is in the notes below. A bigger log doesn't help, because after about 600 MB the 2 GB of memory is full of changed
		// pages. It does make a start after a crash slower: that goes through all of the log, at about 15 seconds of processor time for each 100 MB.
		Args: []string{"serve", "/data/server", "port=" + hemolithPort, "cache_mb=2048", "log_mb=256", "work=1000000000", "memory_mb=512", "rows=100000000"},
		// Files here, and not folders as in the others. The server keeps its users in a database of its own.
		LogDirs:   []string{"server/databases/*/log?", "server/users/log?"},
		Cannot:    map[string]string{"filtered_route": "a search can't leave out links yet"},
		Asked:     "It gets the text of each question every time, with the values beside it. The client uses Go's own HTTP and JSON libraries",
		Isolation: "serialisable (the only one it has), which is stricter than read committed",
		Notes: []string{"Each request goes over HTTP, as JSON, with a password.",
			"It clears its log at 256 MB (`log_mb`). **That isn't its default, which is 64.** Postgres has 8 GB here (`max_wal_size`). We loaded further from a " +
				"copy with 18.5 million rows, two servers side by side for five minutes: 64 MB saved 0.73 million rows and 1,024 MB saved 2.30 million. " +
				"In a second pair, 256 MB saved 3.39 million and 4,096 MB saved 3.34 million. The disk was much busier during the first pair, so the " +
				"two pairs can't be compared with each other.",
			"It has no way to turn saving off, so the safety check can't be shown one that does.",
			"`friend_feed` is one request that gives the 10 posts. Until 31 December 2026 it asked for the 10 newest of each friend, and the client picked from " +
				"those. So older figures for it can't be compared with newer ones."},
	}, openHemolith)
}

type hemolithDB struct {
	cfg       Config
	queries   map[string]string
	login     string
	loadBatch int
	loadStops []Stop
}

func openHemolith(_ context.Context, c Config) (DB, error) {
	q, err := readQueries(filepath.Join(c.Settings, "hemolith", "queries.txt"), "-- name: ")
	if err != nil {
		return nil, err
	}
	for items := 1; items <= 5; items++ {
		q[fmt.Sprintf("place_order_%d", items)] = placeOrderText(items)
	}
	switch c.Options["feed"] {
	case "", "plain":
	case "client": // the driver does the last step
		q["friend_feed"] = q["friend_feed_each"]
	default:
		return nil, fmt.Errorf("feed is plain or client, not %q", c.Options["feed"])
	}
	batch := usualLoadBatch
	if text, given := c.Options["batch"]; given {
		if batch, err = strconv.Atoi(text); err != nil || batch < 1 {
			return nil, fmt.Errorf("batch is how many rows go in each request, not %q", text)
		}
	}
	return &hemolithDB{cfg: c, queries: q, loadBatch: batch, login: "Basic " + base64.StdEncoding.EncodeToString([]byte("bench:"+os.Getenv("BENCH_PASSWORD")))}, nil
}

// placeOrderText is one request, so all of it happens or none of it does. `update one` refuses if the product is short.
func placeOrderText(items int) string {
	var take, lines, total []string
	for i := 1; i <= items; i++ {
		take = append(take, fmt.Sprintf("update one Product set stock = stock - $q%d where id = $p%d and stock >= $q%d", i, i, i))
		total = append(total, fmt.Sprintf("one(Product where id = $p%d).price * $q%d", i, i))
		lines = append(lines, fmt.Sprintf("insert into Line set order = $id, line = %d, product = $p%d, quantity = $q%d, price = one(Product where id = $p%d).price", i, i, i, i))
	}
	order := "insert into Order set id = $id, customer = $customer, placed_at = $placed_at, status = $status, note = $note, total = " + strings.Join(total, " + ")
	return strings.Join(slices.Concat(take, []string{order}, lines, []string{"select total from Order where id = $id"}), ";\n")
}

// ------------------------------------------------------------ IDs

// Our numbers as UUIDv7. The time in each is a moment in 2026 plus the number, so a higher number gives a higher ID. The rest looks random, as
// it would in an app.
const firstMoment = int64(1_767_225_600_000)

func hemolithID(n int64) string {
	x := uint64(n) + 0x9e3779b97f4a7c15
	x = (x ^ x>>30) * 0xbf58476d1ce4e5b9
	x = (x ^ x>>27) * 0x94d049bb133111eb
	x ^= x >> 31
	ms := uint64(firstMoment + n)
	return fmt.Sprintf("%08x-%04x-7%03x-%04x-%012x", ms>>16, ms&0xffff, x>>52, 0x8000|x>>38&0x3fff, (x*0xd6e8feb86659fd93)>>16)
}

// asNumber reads an ID back as our number.
type asNumber int64

func (n *asNumber) UnmarshalJSON(b []byte) error {
	if len(b) != 38 || b[0] != '"' || b[9] != '-' {
		return fmt.Errorf("%s isn't an ID", b)
	}
	high, err1 := strconv.ParseInt(string(b[1:9]), 16, 64)
	low, err2 := strconv.ParseInt(string(b[10:14]), 16, 64)
	if err := errors.Join(err1, err2); err != nil {
		return err
	}
	*n = asNumber(high<<16 + low - firstMoment)
	// The rest of the ID follows from the number too. If it's anything else, the server mixed up two rows.
	if want := hemolithID(int64(*n)); string(b[1:37]) != want {
		return fmt.Errorf("%s isn't one of ours. %d is %s", b, *n, want)
	}
	return nil
}

// ------------------------------------------------------------ requests

type hemolithRequest struct {
	Database   string         `json:"database"`
	Query      string         `json:"query"`
	Parameters map[string]any `json:"parameters,omitempty"`
	TimeLimit  int64          `json:"time_limit_ms,omitempty"`
}

type hemolithAnswer struct {
	Rows     []hemolithRow  `json:"rows"`
	Changed  int64          `json:"changed"`
	Complete bool           `json:"complete"`
	Error    *hemolithError `json:"error"`
}

type hemolithError struct {
	Code      string `json:"code"`
	Message   string `json:"message"`
	MaybeDone *bool  `json:"maybe_done"` // if it isn't there, nobody knows either
}

func (e *hemolithError) Error() string { return "hemolith: " + e.Code + ": " + e.Message }

type hemolithRow []json.RawMessage

func (r hemolithRow) read(into ...any) error {
	if len(r) != len(into) {
		return fmt.Errorf("%w: expected %d columns, got %d", errBadAnswer, len(into), len(r))
	}
	for i, v := range r {
		if string(v) == "null" { // nothing we ask for can be missing, and Go would leave a 0 there
			return fmt.Errorf("%w: column %d has nothing in it", errBadAnswer, i+1)
		}
		if err := json.Unmarshal(v, into[i]); err != nil {
			return fmt.Errorf("%w: column %d: %w", errBadAnswer, i+1, err)
		}
	}
	return nil
}

type hemolithClient struct {
	db   *hemolithDB
	http *http.Client
}

func (d *hemolithDB) client() *hemolithClient {
	t := &http.Transport{MaxIdleConnsPerHost: 1, DisableCompression: true, DialContext: (&net.Dialer{Timeout: 5 * time.Second}).DialContext}
	return &hemolithClient{db: d, http: &http.Client{Transport: t}}
}

type values = map[string]any

func (c *hemolithClient) send(ctx context.Context, r hemolithRequest) (*http.Response, error) {
	r.Database = hemolithDatabase
	body, err := json.Marshal(r)
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", "http://127.0.0.1:"+hemolithPort+"/query", bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", c.db.login)
	name := rand.Text()
	req.Header.Set(requestName, name)
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("%w: %w", errUnknown, err)
	}
	if named := resp.Header.Values(requestName); len(named) != 1 || named[0] != name {
		resp.Body.Close()
		return nil, fmt.Errorf("%w: the answer has another request's name, or none", errUnknown)
	}
	return resp, nil
}

// requestName is the header with a new name for each request. An answer without that name settles nothing, because it may be a late one to another request.
const requestName = "Hemolith-Request"

// eachRowOf hands over one row at a time, because an answer with 15 million of them doesn't fit in memory at once. It only counts as an answer
// if the end says that it's whole.
func (c *hemolithClient) eachRowOf(ctx context.Context, r hemolithRequest, row func(hemolithRow) error) error {
	resp, err := c.send(ctx, r)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	return readRows(resp.Body, resp.StatusCode, row)
}

func readRows(from io.Reader, status int, row func(hemolithRow) error) error {
	d := json.NewDecoder(bufio.NewReaderSize(from, 1<<20))
	if t, err := d.Token(); err != nil || t != json.Delim('{') {
		return fmt.Errorf("status %d, and an answer that isn't an object: %v %v", status, t, err)
	}
	var end hemolithAnswer // everything but the rows
	for d.More() {
		key, err := d.Token()
		if err != nil {
			return err
		}
		switch key {
		case "rows":
			if t, err := d.Token(); err != nil || t != json.Delim('[') {
				return fmt.Errorf("rows aren't a list: %v %v", t, err)
			}
			for d.More() {
				var one hemolithRow
				if err := d.Decode(&one); err != nil {
					return err
				}
				if err := row(one); err != nil {
					return err
				}
			}
			_, err = d.Token() // the end of the list
		case "complete":
			err = d.Decode(&end.Complete)
		case "error":
			err = d.Decode(&end.Error)
		default:
			var other json.RawMessage
			err = d.Decode(&other)
		}
		if err != nil {
			return err
		}
	}
	if _, err := d.Token(); err != nil {
		return err
	}
	switch {
	case end.Error != nil:
		return end.Error
	case status != http.StatusOK || !end.Complete:
		return fmt.Errorf("status %d, and the answer wasn't whole", status)
	}
	return nil
}

// ask sends one request. If it's a write and the answer never comes, the error is errUnknown.
func (c *hemolithClient) ask(ctx context.Context, r hemolithRequest) (hemolithAnswer, error) {
	var a hemolithAnswer
	resp, err := c.send(ctx, r)
	if err != nil {
		return a, err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return a, fmt.Errorf("%w: %w", errUnknown, err)
	}
	if err := json.Unmarshal(raw, &a); err != nil {
		return a, fmt.Errorf("%w: status %d, %.300s: %w", errUnknown, resp.StatusCode, raw, err)
	}
	switch {
	case a.Error != nil && (a.Error.MaybeDone == nil || *a.Error.MaybeDone):
		return a, fmt.Errorf("%w: %w", errUnknown, a.Error)
	case a.Error != nil:
		return a, a.Error
	case resp.StatusCode != http.StatusOK || !a.Complete:
		return a, fmt.Errorf("%w: status %d, and the answer wasn't whole", errUnknown, resp.StatusCode)
	}
	return a, nil
}

func (c *hemolithClient) named(ctx context.Context, name string, v values) (hemolithAnswer, error) {
	return c.ask(ctx, hemolithRequest{Query: c.db.queries[name], Parameters: v})
}

// refusedWith says whether it was refused for this reason, and nothing can have happened.
func refusedWith(err error, code string) bool {
	var e *hemolithError
	return errors.As(err, &e) && e.Code == code && !errors.Is(err, errUnknown)
}

// ------------------------------------------------------------ the database

func (d *hemolithDB) Client(context.Context) (Client, error) { return d.client(), nil }
func (d *hemolithDB) Retries() int64                         { return 0 } // one write runs at a time, so none has to be run again
func (d *hemolithDB) Close() error                           { return nil }

func (d *hemolithDB) Settings(ctx context.Context) (map[string]string, error) {
	req, err := http.NewRequestWithContext(ctx, "GET", "http://127.0.0.1:"+hemolithPort+"/health", nil)
	if err != nil {
		return nil, err
	}
	c := d.client() // so that it's a new connection
	defer c.Close()
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("status %d", resp.StatusCode)
	}
	// A workload's name here says in which way it was asked. bench.py only compares figures for it if that's the same.
	feed := "one request that gives the 10 posts"
	if d.cfg.Options["feed"] == "client" {
		feed = "the client picks from the 10 newest of each friend"
	}
	return map[string]string{"saves writes": "always, before it answers", "friend_feed": feed}, nil
}

// Rows go in with ordinary requests, because Hemolith has no faster way yet. This many are in each, unless `--opt batch=` says otherwise.
// It loads 1.6 times as fast as with 250. A request can have 10,000 parameters at most, so 4,000 rows don't fit.
const usualLoadBatch = 1000

// Loading and adding everything up may take the longest that the server allows for one request, in milliseconds. Its usual 30 seconds
// wasn't enough: while its log was being cleared on a busy disk, no write finished for 41 seconds. What gets timed keeps the usual limit.
const longestRequest = 600_000

type hemolithTable struct {
	file, insert string
	ids          []int // which CSV columns are IDs
}

var hemolithTables = [][]hemolithTable{
	{
		{"customers", "insert into Customer set id = $, email = $, name = $, city = $, joined = $, note = $", []int{0}},
		{"products", "insert into Product set id = $, sku = $, name = $, category = $, price = $, stock = $", []int{0}},
		{"people", "insert into Person set id = $, name = $, city = $, joined = $", []int{0}},
	}, {
		{"orders", "insert into Order set id = $, customer = $, placed_at = $, status = $, total = $, note = $", []int{0, 1}},
		{"friendships", "insert into Friendship set a = $, b = $, since = $", []int{0, 1}},
		{"posts", "insert into Post set id = $, author = $, created_at = $, text = $", []int{0, 1}},
	}, {
		{"order_lines", "insert into Line set order = $, line = $, product = $, quantity = $, price = $", []int{0, 2}},
		{"likes", "insert into Liked set person = $, post = $, at = $", []int{0, 1}},
	},
}

func (d *hemolithDB) Load(ctx context.Context, csvDir string) error {
	schema, err := os.ReadFile(filepath.Join(d.cfg.Settings, "hemolith", "schema.txt"))
	if err != nil {
		return err
	}
	c := d.client()
	defer c.Close()
	if _, err := c.ask(ctx, hemolithRequest{Query: string(schema)}); err != nil {
		return err
	}
	const most = 3 // tables in a group
	beats := make([]beat, most*loadersEach)
	stops := watchForStops(d.cfg.Disk, beats, func(s Stop) { fmt.Fprintf(os.Stderr, "  STOP: %s\n", s) })
	defer func() { d.loadStops = stops() }()
	for _, group := range hemolithTables {
		jobs := make([]func(context.Context) error, len(group))
		for i, t := range group {
			jobs[i] = func(ctx context.Context) error {
				return d.loadTable(ctx, csvDir, t, beats[i*loadersEach:][:loadersEach])
			}
		}
		if err := untilOneFails(ctx, jobs); err != nil {
			return err
		}
	}
	return nil
}

// loadersEach is how many connections load one table.
const loadersEach = 4

// LoadStops says when no table got a row in for a second or more.
func (d *hemolithDB) LoadStops() []Stop { return append([]Stop{}, d.loadStops...) }

// untilOneFails does all of these side by side, stops the rest as soon as one fails, and returns why that one did. On the large data
// the others can have an hour to go, and what they load by then is no use to anyone.
func untilOneFails(ctx context.Context, jobs []func(context.Context) error) error {
	ctx, stop := context.WithCancelCause(ctx)
	defer stop(nil)
	var wg sync.WaitGroup
	for _, job := range jobs {
		wg.Go(func() {
			if err := job(ctx); err != nil {
				stop(err) // only the first one counts
			}
		})
	}
	wg.Wait()
	return context.Cause(ctx)
}

func (d *hemolithDB) loadTable(ctx context.Context, csvDir string, t hemolithTable, beats []beat) error {
	began := time.Now()
	parts := strings.Split(t.insert, "$")
	width := len(parts) - 1
	text := func(rows int) string {
		var s strings.Builder
		for r := range rows {
			if r > 0 {
				s.WriteString("; ")
			}
			for i, p := range parts {
				s.WriteString(p)
				if i < width {
					fmt.Fprintf(&s, "$v%d", r*width+i)
				}
			}
		}
		return s.String()
	}
	loadBatch := d.loadBatch
	whole := text(loadBatch)
	names := make([]string, loadBatch*width)
	for i := range names {
		names[i] = fmt.Sprintf("v%d", i)
	}

	batches := make(chan values, 8)
	errs := make(chan error, len(beats)+1)
	ctx, stop := context.WithCancel(ctx)
	defer stop()
	var wg sync.WaitGroup
	var heard answers
	defer heard.watch("loading " + t.file)()
	for i := range beats {
		wg.Go(func() {
			c := d.client()
			defer c.Close()
			for v := range batches {
				q := whole
				if len(v) < len(names) {
					q = text(len(v) / width)
				}
				if _, err := c.ask(ctx, hemolithRequest{Query: q, Parameters: v, TimeLimit: longestRequest}); err != nil {
					errs <- fmt.Errorf("%s: %w", t.file, err)
					stop()
					return
				}
				heard.came()
				beats[i].now(time.Now())
			}
		})
	}
	isText := textColumns[t.file]
	v, rows := values{}, 0
	// The large data takes hours, so say each minute how it's going. A load that gets slower and slower shows here.
	lastSaid, lastRows := began, 0
	send := func() error {
		if since := time.Since(lastSaid); since >= time.Minute {
			fmt.Fprintf(os.Stderr, "  %s %s: %d rows so far, %.0f a second in the last %.0f s\n",
				time.Now().UTC().Format("15:04:05"), t.file, rows, float64(rows-lastRows)/since.Seconds(), since.Seconds())
			lastSaid, lastRows = time.Now(), rows
		}
		select {
		case batches <- v:
			v = values{}
			return nil
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	err := eachRow(filepath.Join(csvDir, t.file+".csv"), func(cols [][]byte) error {
		for i, col := range cols {
			name := names[len(v)]
			if isText != nil && isText[i] {
				v[name] = string(col)
				continue
			}
			n, err := strconv.ParseInt(string(col), 10, 64)
			if err != nil {
				return err
			}
			if slices.Contains(t.ids, i) {
				v[name] = hemolithID(n)
			} else {
				v[name] = n
			}
		}
		rows++
		if len(v) == len(names) {
			return send()
		}
		return nil
	})
	if err == nil && len(v) > 0 {
		err = send()
	}
	close(batches)
	wg.Wait()
	close(errs)
	for e := range errs {
		return e // why it stopped, which `err` doesn't know
	}
	if err == nil {
		took := time.Since(began)
		fmt.Fprintf(os.Stderr, "  %s: %d rows in %.1f s, %.0f a second\n", t.file, rows, took.Seconds(), float64(rows)/took.Seconds())
	}
	return err
}

func (d *hemolithDB) Totals(ctx context.Context) (map[string]int64, error) {
	return d.count(ctx, false)
}

func (d *hemolithDB) Changes(ctx context.Context) (map[string]int64, error) {
	return d.count(ctx, true)
}

// count reads every row that it adds up. The sums that need our own numbers are done here, because Hemolith only has the IDs we made from them.
func (d *hemolithDB) count(ctx context.Context, changes bool) (map[string]int64, error) {
	c := d.client()
	defer c.Close()
	out := map[string]int64{}
	var failed error
	each := func(query string, row func(hemolithRow) error) {
		if failed != nil {
			return
		}
		if err := c.eachRowOf(ctx, hemolithRequest{Query: query, TimeLimit: longestRequest}, row); err != nil {
			failed = fmt.Errorf("%s: %w", query, err)
		}
	}
	sums := func(query string, names ...string) {
		each(query, func(r hemolithRow) error {
			for i, name := range names {
				var n int64
				if err := json.Unmarshal(r[i], &n); err != nil {
					return err
				}
				out[name] = n
			}
			return nil
		})
	}
	if changes {
		for _, n := range []string{"new_orders", "new_order_total", "new_order_lines", "new_line_quantity", "new_line_value", "new_line_products"} {
			out[n] = 0
		}
		sums("select count(*) as n from Order", "orders")
		sums("select count(*) as n from Line", "order_lines")
		sums("select sum(stock) as n from Product", "stock")
	} else {
		out["line_products"], out["friend_since_seconds"] = 0, 0
		sums("select count(*) as n from Customer", "customers")
		sums("select count(*) as n, sum(stock) as s from Product", "products", "stock")
		sums("select count(*) as n, sum(total) as s from Order", "orders", "order_total")
		sums("select count(*) as n, sum(quantity) as q, sum(quantity * price) as v from Line", "order_lines", "line_quantity", "line_value")
		each("select product.id as product, sum(quantity) as n from Line group by product", func(r hemolithRow) error {
			var product asNumber
			var n int64
			err := r.read(&product, &n)
			out["line_products"] += int64(product) * n
			return err
		})
		sums("select count(*) as n from Person", "people")
		sums("select count(*) as n from Friendship", "friendships")
		each("select since from Friendship", func(r hemolithRow) error {
			var since int64
			err := r.read(&since)
			out["friend_since_seconds"] += since / 1000
			return err
		})
		sums("select count(*) as n from Post", "posts")
		sums("select count(*) as n from Liked", "likes")
	}
	each("select id, status, total from Order", func(r hemolithRow) error {
		var id asNumber
		var status string
		var total int64
		err := r.read(&id, &status, &total)
		addStatus(out, status, 1, int64(id))
		if changes && int64(id) >= newOrderBase {
			out["new_orders"]++
			out["new_order_total"] += total
		}
		return err
	})
	if changes {
		each("select product.id as product, quantity, price from Line where order.id >= '"+hemolithID(newOrderBase)+"'", func(r hemolithRow) error {
			var product asNumber
			var quantity, price int64
			err := r.read(&product, &quantity, &price)
			out["new_order_lines"]++
			out["new_line_quantity"] += quantity
			out["new_line_value"] += quantity * price
			out["new_line_products"] += quantity * int64(product)
			return err
		})
	}
	return out, failed
}

func (d *hemolithDB) Rows(ctx context.Context, stock func(product, left int64), line func(order, number, product, quantity, price int64)) error {
	c := d.client()
	defer c.Close()
	var order, product asNumber
	var number, n, price int64
	err := c.eachRowOf(ctx, hemolithRequest{Query: "select id, stock from Product", TimeLimit: longestRequest}, func(r hemolithRow) error {
		err := r.read(&product, &n)
		stock(int64(product), n)
		return err
	})
	if err != nil {
		return err
	}
	return c.eachRowOf(ctx, hemolithRequest{Query: "select order.id as order, line, product.id as product, quantity, price from Line where order.id >= '" +
		hemolithID(newOrderBase) + "'", TimeLimit: longestRequest}, func(r hemolithRow) error {
		err := r.read(&order, &number, &product, &n, &price)
		line(int64(order), number, int64(product), n, price)
		return err
	})
}

// ------------------------------------------------------------ the questions

func (c *hemolithClient) Close() error { c.http.CloseIdleConnections(); return nil }

// one reads the only row, if there is one.
func (a hemolithAnswer) one(into ...any) (bool, error) {
	switch len(a.Rows) {
	case 0:
		return false, nil
	case 1:
		return true, a.Rows[0].read(into...)
	}
	return false, fmt.Errorf("%w: expected one row, got %d", errBadAnswer, len(a.Rows))
}

func (c *hemolithClient) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	o := Order{ID: id}
	a, err := c.named(ctx, "order_by_id", values{"id": hemolithID(id)})
	if err != nil {
		return o, false, err
	}
	ok, err := a.one((*asNumber)(&o.Customer), &o.PlacedAt, &o.Status, &o.Total, &o.Note)
	return o, ok, err
}

func (c *hemolithClient) CustomerByEmail(ctx context.Context, email string) (Customer, bool, error) {
	u := Customer{Email: email}
	a, err := c.named(ctx, "customer_by_email", values{"email": email})
	if err != nil {
		return u, false, err
	}
	ok, err := a.one((*asNumber)(&u.ID), &u.Name, &u.City, &u.Joined, &u.Note)
	return u, ok, err
}

func (c *hemolithClient) CustomerOrders(ctx context.Context, id int64) (CustomerOrders, bool, error) {
	var out CustomerOrders
	a, err := c.named(ctx, "customer_orders", values{"id": hemolithID(id)})
	if err != nil {
		return out, false, err
	}
	var newest []hemolithRow
	ok, err := a.one(&out.Name, &newest)
	for _, r := range newest {
		var o OrderBrief
		if err == nil {
			err = r.read((*asNumber)(&o.ID), &o.PlacedAt, &o.Status, &o.Total)
		}
		out.Orders = append(out.Orders, o)
	}
	return out, ok, err
}

func (c *hemolithClient) ProductsByCategory(ctx context.Context) ([]Category, error) {
	a, err := c.named(ctx, "products_by_category", nil)
	out := make([]Category, len(a.Rows))
	for i, r := range a.Rows {
		if err == nil {
			err = r.read(&out[i].Name, &out[i].Products, &out[i].Stock, &out[i].Lowest, &out[i].Highest)
		}
	}
	return out, err
}

func (c *hemolithClient) InsertOrder(ctx context.Context, o Order) error {
	_, err := c.named(ctx, "insert_order", values{"id": hemolithID(o.ID), "customer": hemolithID(o.Customer), "placed_at": o.PlacedAt,
		"status": o.Status, "total": o.Total, "note": o.Note})
	switch {
	case refusedWith(err, "missing_row"):
		return errNoCustomer
	case refusedWith(err, "id_taken"):
		return errIDTaken
	}
	return err
}

func (c *hemolithClient) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	v := values{"id": hemolithID(o.ID), "customer": hemolithID(o.Customer), "placed_at": o.PlacedAt, "status": o.Status, "note": o.Note}
	for i, it := range items {
		n := strconv.Itoa(i + 1)
		v["p"+n], v["q"+n] = hemolithID(it.Product), it.Quantity
	}
	a, err := c.named(ctx, fmt.Sprintf("place_order_%d", len(items)), v)
	switch {
	case refusedWith(err, "not_one"):
		return 0, false, nil
	case refusedWith(err, "missing_row"):
		return 0, false, errNoCustomer
	case err != nil:
		return 0, false, err
	}
	var total int64
	ok, err := a.one(&total)
	return total, ok, err
}

func (c *hemolithClient) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	a, err := c.named(ctx, "update_order", values{"id": hemolithID(id), "status": status})
	return a.Changed > 0, err
}

func (c *hemolithClient) DeleteOrder(ctx context.Context, id int64) (bool, error) {
	a, err := c.named(ctx, "delete_order", values{"id": hemolithID(id)})
	return a.Changed > 0, err
}

// loseLines is a mistake that plant.go makes on purpose.
func (c *hemolithClient) loseLines(ctx context.Context, order int64) error {
	a, err := c.ask(ctx, hemolithRequest{Query: "delete from Line where order.id = $id", Parameters: values{"id": hemolithID(order)}})
	if err == nil && a.Changed == 0 {
		return errors.New("there were no lines to lose")
	}
	return err
}

func (c *hemolithClient) FriendsOfFriends(ctx context.Context, person int64) ([]Suggestion, error) {
	a, err := c.named(ctx, "friends_of_friends", values{"id": hemolithID(person)})
	var out []Suggestion
	for _, r := range a.Rows {
		var s Suggestion
		if err == nil {
			err = r.read((*asNumber)(&s.Person), &s.Shared)
		}
		out = append(out, s)
	}
	return out, err
}

func (c *hemolithClient) Reachable3(ctx context.Context, person int64) (n int64, err error) {
	a, err := c.named(ctx, "reachable_3", values{"id": hemolithID(person)})
	if err != nil {
		return 0, err
	}
	there, err := a.one(&n)
	if err == nil && !there {
		err = fmt.Errorf("%w: there's no row with the count in it", errBadAnswer)
	}
	return n, err
}

func (c *hemolithClient) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	a, err := c.named(ctx, "shortest_route", values{"from": hemolithID(from), "to": hemolithID(to)})
	if err != nil {
		return nil, err
	}
	var route []asNumber
	if _, err := a.one(&route); err != nil {
		return nil, err
	}
	var out []int64
	for _, n := range route {
		out = append(out, int64(n))
	}
	return out, nil
}

// FilteredRoute isn't asked: a query can choose among the routes a search finds, but not which links it may use.
func (c *hemolithClient) FilteredRoute(context.Context, int64, int64, int64) ([]int64, error) {
	return nil, errors.New("hemolith: a search can't leave out links yet")
}

func (c *hemolithClient) FriendFeed(ctx context.Context, person int64) ([]FeedItem, error) {
	a, err := c.named(ctx, "friend_feed", values{"id": hemolithID(person)})
	var out []FeedItem
	if c.db.cfg.Options["feed"] != "client" {
		for _, r := range a.Rows {
			var f FeedItem
			if err == nil {
				err = r.read((*asNumber)(&f.Post), &f.CreatedAt, (*asNumber)(&f.Author), &f.AuthorName, &f.Text, &f.Likes)
			}
			out = append(out, f)
		}
		return out, err
	}
	for _, r := range a.Rows {
		var author asNumber
		var name string
		var posts []hemolithRow
		if err == nil {
			err = r.read(&author, &name, &posts)
		}
		for _, p := range posts {
			f := FeedItem{Author: int64(author), AuthorName: name}
			if err == nil {
				err = p.read((*asNumber)(&f.Post), &f.CreatedAt, &f.Text, &f.Likes)
			}
			out = append(out, f)
		}
	}
	slices.SortFunc(out, hemolithNewer)
	return out[:min(len(out), 10)], err
}

// hemolithNewer puts the newest post first, and the highest ID first if times tie.
var hemolithNewer = func(a, b FeedItem) int {
	return cmp.Or(cmp.Compare(b.CreatedAt, a.CreatedAt), cmp.Compare(b.Post, a.Post))
}
