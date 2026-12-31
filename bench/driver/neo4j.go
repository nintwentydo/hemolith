package main

import (
	"context"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/neo4j/neo4j-go-driver/v6/neo4j"
	"github.com/neo4j/neo4j-go-driver/v6/neo4j/config"
)

var neoPort = port(27687)

func init() {
	register(Spec{
		Name: "neo4j", Label: "Neo4j Community 2026.11", IsDatabase: true,
		Image:      "neo4j@sha256:cc4a557fe6ca37e102b27f2955cacc761d5eb7429d1c7d44da85f3cf28f80fea",
		Entrypoint: "/settings/neo4j/start.sh", Args: []string{"console"},
		Prepare:   []Step{{Entrypoint: "/settings/neo4j/import.sh"}},
		PlainCSV:  true,
		Env:       map[string]string{"BOLT_PORT": neoPort},
		LogDirs:   []string{"neo4j/transactions"},
		Asked:     "It gets the text of each question every time, and looks up the plan it made before",
		Isolation: "read committed (its default)",
		Notes: []string{
			"Community Edition doesn't include Enterprise's faster parallel and pipelined query runtimes.",
			"It can't enforce a rule such as stock staying above zero, so place_order checks that itself.",
		},
	}, openNeo4j)
}

type neoDB struct {
	driver  neo4j.Driver
	queries map[string]string
	dir     string
	retries atomic.Int64
}

func openNeo4j(ctx context.Context, c Config) (DB, error) {
	dir := filepath.Join(c.Settings, "neo4j")
	q, err := readQueries(filepath.Join(dir, "queries.cypher"), "// name: ")
	if err != nil {
		return nil, err
	}
	d, err := neo4j.NewDriver("bolt://127.0.0.1:"+neoPort, neo4j.NoAuth(), func(k *config.Config) {
		k.MaxConnectionPoolSize = 200
		k.TelemetryDisabled = true
		k.ConnectionLivenessCheckTimeout = time.Hour
	})
	return &neoDB{driver: d, queries: q, dir: dir}, err
}

func (d *neoDB) Retries() int64 { return d.retries.Load() }
func (d *neoDB) Close() error   { return d.driver.Close(context.Background()) }

func (d *neoDB) session(ctx context.Context, mode neo4j.AccessMode) neo4j.Session {
	// Bookmarks make one session wait to see another's writes, which only matters in a cluster.
	return d.driver.NewSession(ctx, neo4j.SessionConfig{DatabaseName: "neo4j", AccessMode: mode, FetchSize: neo4j.FetchAll})
}

func (d *neoDB) Load(ctx context.Context, _ string) error {
	raw, err := os.ReadFile(filepath.Join(d.dir, "constraints.cypher"))
	if err != nil {
		return err
	}
	c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeWrite)}
	defer c.Close()
	for _, line := range strings.Split(string(raw), "\n") {
		if line == "" || strings.HasPrefix(line, "//") {
			continue
		}
		if _, err := c.run(ctx, strings.TrimSuffix(line, ";"), nil); err != nil {
			return fmt.Errorf("%s: %w", line, err)
		}
	}
	// Stopping the server writes everything out, so there's no checkpoint to ask for here. Community can't be asked anyway.
	_, err = c.run(ctx, "CALL db.awaitIndexes(3600)", nil)
	return err
}

type neoCount struct{ names, cypher string }

func (d *neoDB) Changes(ctx context.Context) (map[string]int64, error) {
	out, err := d.count(ctx, []neoCount{
		{"orders", "MATCH (n:Order) RETURN count(n)"},
		{"order_lines", "MATCH ()-[l:CONTAINS]->() RETURN count(l)"},
		{"stock", "MATCH (n:Product) RETURN sum(n.stock)"},
		{"new_orders new_order_total", fmt.Sprintf("MATCH (n:Order) WHERE n.id >= %d RETURN count(n), sum(n.total)", newOrderBase)},
		{"new_order_lines new_line_quantity new_line_value new_line_products", fmt.Sprintf("MATCH (n:Order)-[l:CONTAINS]->(p) WHERE n.id >= %d "+
			"RETURN count(l), sum(l.quantity), sum(l.quantity * l.price), sum(l.quantity * p.id)", newOrderBase)},
	})
	if err != nil {
		return nil, err
	}
	return out, d.statuses(ctx, out)
}

func (d *neoDB) statuses(ctx context.Context, out map[string]int64) error {
	return d.eachPart(ctx, "Order", "RETURN n.status, count(*), sum(n.id)", func(v []any) {
		addStatus(out, v[0].(string), v[1].(int64), v[2].(int64))
	})
}

func (d *neoDB) count(ctx context.Context, questions []neoCount) (map[string]int64, error) {
	c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeRead)}
	defer c.Close()
	out := map[string]int64{}
	for _, q := range questions {
		rows, err := c.run(ctx, q.cypher, nil)
		if err != nil {
			return nil, err
		}
		for i, n := range strings.Fields(q.names) {
			out[n] = rows[0].Values[i].(int64)
		}
	}
	return out, nil
}

func (d *neoDB) Totals(ctx context.Context) (map[string]int64, error) {
	out, err := d.count(ctx, []neoCount{
		{"customers", "MATCH (n:Customer) RETURN count(n)"},
		{"products stock", "MATCH (n:Product) RETURN count(n), sum(n.stock)"},
		{"orders order_total", "MATCH (n:Order) RETURN count(n), sum(n.total)"},
		{"order_lines", "MATCH ()-[l:CONTAINS]->() RETURN count(l)"},
		{"people", "MATCH (n:Person) RETURN count(n)"},
		{"friendships", "MATCH ()-[f:FRIEND]->() RETURN count(f)"},
		{"posts", "MATCH (n:Post) RETURN count(n)"},
		{"likes", "MATCH ()-[l:LIKES]->() RETURN count(l)"},
	})
	if err != nil {
		return nil, err
	}
	// Reading every link has to find as many as Neo4j says it has, and then their sums are over all of them.
	for _, p := range []struct{ label, link, names, sums string }{
		{"Order", "CONTAINS", "order_lines line_quantity line_value line_products", "sum(l.quantity), sum(l.quantity * l.price), sum(l.quantity * m.id)"},
		{"Person", "FRIEND", "friendships friend_since_seconds", "sum(l.since / 1000)"},
	} {
		names, read := strings.Fields(p.names), int64(0)
		err := d.eachPart(ctx, p.label, "MATCH (n)-[l:"+p.link+"]->(m) RETURN count(l), "+p.sums, func(v []any) {
			read += v[0].(int64)
			for i, n := range names[1:] {
				out[n] += v[i+1].(int64)
			}
		})
		if err != nil {
			return nil, err
		}
		if read != out[names[0]] {
			return nil, fmt.Errorf("%s: Neo4j says it has %d links, and reading them found %d", p.link, out[names[0]], read)
		}
	}
	return out, d.statuses(ctx, out)
}

func (d *neoDB) Rows(ctx context.Context, stock func(product, left int64), line func(order, number, product, quantity, price int64)) error {
	c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeRead)}
	defer c.Close()
	n := func(r *neo4j.Record, i int) int64 { return r.Values[i].(int64) }
	rows, err := c.run(ctx, "MATCH (p:Product) RETURN p.id, p.stock", nil)
	if err != nil {
		return err
	}
	for _, r := range rows {
		stock(n(r, 0), n(r, 1))
	}
	rows, err = c.run(ctx, fmt.Sprintf("MATCH (o:Order)-[l:CONTAINS]->(p) WHERE o.id >= %d RETURN o.id, l.line, p.id, l.quantity, l.price", newOrderBase), nil)
	for _, r := range rows {
		line(n(r, 0), n(r, 1), n(r, 2), n(r, 3), n(r, 4))
	}
	return err
}

// eachPart asks one question of every node with a label, a range of IDs at a time, four ranges at once, and hands over each row.
// Community runs a query on one core, so a single query over 45 million order lines takes many minutes.
func (d *neoDB) eachPart(ctx context.Context, label, question string, row func(v []any)) error {
	c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeRead)}
	defer c.Close()
	rows, err := c.run(ctx, fmt.Sprintf("MATCH (n:%s) WHERE n.id < %d RETURN coalesce(min(n.id), 0), coalesce(max(n.id), 0)", label, newOrderBase), nil)
	if err != nil {
		return err
	}
	low, high := rows[0].Values[0].(int64), rows[0].Values[1].(int64)
	const parts, workers = 64, 4
	step := (high-low)/parts + 1
	query := "MATCH (n:" + label + ") WHERE n.id >= $from AND n.id < $to " + question
	var next atomic.Int64
	var mu sync.Mutex
	errs := make([]error, workers)
	var wg sync.WaitGroup
	for w := range workers {
		wg.Go(func() {
			c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeRead)}
			defer c.Close()
			for part := next.Add(1) - 1; part <= parts; part = next.Add(1) - 1 {
				from, to := low+part*step, low+(part+1)*step
				if part == parts { // everything new, in one part
					from, to = newOrderBase, math.MaxInt64
				}
				rows, err := c.run(ctx, query, map[string]any{"from": from, "to": to})
				if err != nil {
					errs[w] = err
					return
				}
				mu.Lock()
				for _, r := range rows {
					row(r.Values)
				}
				mu.Unlock()
			}
		})
	}
	wg.Wait()
	return errors.Join(errs...)
}

func (d *neoDB) Settings(ctx context.Context) (map[string]string, error) {
	c := &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeRead)}
	defer c.Close()
	out := map[string]string{}
	// Everything that isn't Neo4j's own default, whether we set it or the image did, and a few that matter whoever set them.
	rows, err := c.run(ctx, `SHOW SETTINGS YIELD name, value, isExplicitlySet WHERE isExplicitlySet OR name IN ['db.format', 'db.checkpoint',
		'db.tx_log.preallocate', 'db.transaction.concurrent.maximum'] RETURN name, value`, nil)
	if err != nil {
		return nil, err
	}
	for _, r := range rows {
		out[r.Values[0].(string)] = fmt.Sprint(r.Values[1])
	}
	// What Java itself says it was started with.
	if rows, err = c.run(ctx, "CALL dbms.queryJmx('java.lang:type=Runtime') YIELD attributes RETURN attributes.InputArguments.value", nil); err != nil {
		return nil, fmt.Errorf("reading the Java options: %w", err)
	}
	out["java options"] = fmt.Sprint(rows[0].Values[0])
	if rows, err = c.run(ctx, "CALL dbms.components() YIELD name, versions, edition RETURN versions[0] + ' ' + edition", nil); err == nil {
		out["version"] = fmt.Sprint(rows[0].Values[0])
	}
	out["flush at commit"] = "always; Neo4j has no setting to turn it off"
	return out, err
}

type neoClient struct {
	d       *neoDB
	s, r    neo4j.Session
	timeout []func(*neo4j.TransactionConfig)
}

func (d *neoDB) Client(ctx context.Context) (Client, error) {
	return &neoClient{d: d, s: d.session(ctx, neo4j.AccessModeWrite), r: d.session(ctx, neo4j.AccessModeRead)}, nil
}

func (c *neoClient) Close() error {
	err := c.s.Close(context.Background())
	if c.r != nil {
		err = errors.Join(err, c.r.Close(context.Background()))
	}
	return err
}

// run sends one query as its own transaction, which takes a single round trip.
func (c *neoClient) run(ctx context.Context, cypher string, params map[string]any) ([]*neo4j.Record, error) {
	return collect(ctx, c.s, cypher, params)
}

func collect(ctx context.Context, s neo4j.Session, cypher string, params map[string]any) ([]*neo4j.Record, error) {
	var opts []func(*neo4j.TransactionConfig)
	if end, ok := ctx.Deadline(); ok {
		opts = append(opts, neo4j.WithTxTimeout(time.Until(end))) // so the server stops working on it too
	}
	res, err := s.Run(ctx, cypher, params, opts...)
	if err != nil {
		return nil, err
	}
	return res.Collect(ctx)
}

func (c *neoClient) read(ctx context.Context, name string, params map[string]any) ([]*neo4j.Record, error) {
	return collect(ctx, c.r, c.d.queries[name], params)
}

func (c *neoClient) write(ctx context.Context, name string, params map[string]any) ([]*neo4j.Record, error) {
	for {
		rows, err := c.run(ctx, c.d.queries[name], params)
		if err == nil {
			return rows, nil
		}
		var ne *neo4j.Neo4jError
		if !errors.As(err, &ne) {
			return nil, fmt.Errorf("%w: %w", errUnknown, err)
		}
		if ne.Code == "Neo.ClientError.Schema.ConstraintValidationFailed" { // an order's ID is all that a write makes and that has to be unique
			return nil, errIDTaken
		}
		if !strings.HasPrefix(ne.Code, "Neo.TransientError.") {
			return nil, err
		}
		c.d.retries.Add(1) // usually a deadlock, and Neo4j undid everything
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
}

func (c *neoClient) OrderByID(ctx context.Context, id int64) (o Order, ok bool, err error) {
	rows, err := c.read(ctx, "order_by_id", map[string]any{"id": id})
	if err != nil || len(rows) == 0 {
		return o, false, err
	}
	v := rows[0].Values
	return Order{v[0].(int64), v[1].(int64), v[2].(int64), v[3].(string), v[4].(int64), v[5].(string)}, true, nil
}

func (c *neoClient) CustomerByEmail(ctx context.Context, email string) (u Customer, ok bool, err error) {
	rows, err := c.read(ctx, "customer_by_email", map[string]any{"email": email})
	if err != nil || len(rows) == 0 {
		return u, false, err
	}
	v := rows[0].Values
	return Customer{v[0].(int64), v[1].(string), v[2].(string), v[3].(string), v[4].(int64), v[5].(string)}, true, nil
}

func (c *neoClient) CustomerOrders(ctx context.Context, id int64) (out CustomerOrders, ok bool, err error) {
	rows, err := c.read(ctx, "customer_orders", map[string]any{"id": id})
	if err != nil || len(rows) == 0 {
		return out, false, err
	}
	out.Name = rows[0].Values[0].(string)
	for _, r := range rows {
		if v := r.Values; v[1] != nil {
			out.Orders = append(out.Orders, OrderBrief{v[1].(int64), v[2].(int64), v[3].(string), v[4].(int64)})
		}
	}
	return out, true, nil
}

func (c *neoClient) ProductsByCategory(ctx context.Context) (out []Category, err error) {
	rows, err := c.read(ctx, "products_by_category", nil)
	for _, r := range rows {
		v := r.Values
		out = append(out, Category{v[0].(string), v[1].(int64), v[2].(int64), v[3].(int64), v[4].(int64)})
	}
	return out, err
}

func (c *neoClient) InsertOrder(ctx context.Context, o Order) error {
	rows, err := c.write(ctx, "insert_order", map[string]any{"id": o.ID, "customer": o.Customer, "placed_at": o.PlacedAt,
		"status": o.Status, "total": o.Total, "note": o.Note})
	if err == nil && len(rows) == 0 {
		return errNoCustomer
	}
	return err
}

func (c *neoClient) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	list := make([]any, len(items))
	for i, it := range items {
		list[i] = []any{int64(i + 1), it.Product, it.Quantity}
	}
	rows, err := c.write(ctx, "place_order", map[string]any{"id": o.ID, "customer": o.Customer, "placed_at": o.PlacedAt,
		"status": o.Status, "note": o.Note, "items": list})
	if err != nil {
		return 0, false, err
	}
	if len(rows) == 0 {
		return 0, false, errNoCustomer
	}
	return rows[0].Values[1].(int64), rows[0].Values[0].(bool), nil
}

func (c *neoClient) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	rows, err := c.write(ctx, "update_order", map[string]any{"id": id, "status": status})
	return len(rows) == 1, err
}

func (c *neoClient) DeleteOrder(ctx context.Context, id int64) (bool, error) {
	rows, err := c.write(ctx, "delete_order", map[string]any{"id": id})
	return len(rows) == 1, err
}

func (c *neoClient) FriendsOfFriends(ctx context.Context, person int64) (out []Suggestion, err error) {
	rows, err := c.read(ctx, "friends_of_friends", map[string]any{"id": person})
	for _, r := range rows {
		out = append(out, Suggestion{r.Values[0].(int64), r.Values[1].(int64)})
	}
	return out, err
}

func (c *neoClient) Reachable3(ctx context.Context, person int64) (int64, error) {
	rows, err := c.read(ctx, "reachable_3", map[string]any{"id": person})
	if err != nil {
		return 0, err
	}
	if len(rows) == 1 {
		if n, ok := rows[0].Values[0].(int64); ok {
			return n, nil
		}
	}
	return 0, fmt.Errorf("%w: expected one row with a number, got %d rows", errBadAnswer, len(rows))
}

func route(rows []*neo4j.Record, err error) ([]int64, error) {
	if err != nil || len(rows) == 0 {
		return nil, err
	}
	ids := rows[0].Values[0].([]any)
	out := make([]int64, len(ids))
	for i, v := range ids {
		out[i] = v.(int64)
	}
	return out, nil
}

func (c *neoClient) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	return route(c.read(ctx, "shortest_route", map[string]any{"from": from, "to": to}))
}

func (c *neoClient) FilteredRoute(ctx context.Context, from, to, since int64) ([]int64, error) {
	return route(c.read(ctx, "filtered_route", map[string]any{"from": from, "to": to, "since": since}))
}

func (c *neoClient) FriendFeed(ctx context.Context, person int64) (out []FeedItem, err error) {
	rows, err := c.read(ctx, "friend_feed", map[string]any{"id": person})
	for _, r := range rows {
		v := r.Values
		out = append(out, FeedItem{v[0].(int64), v[1].(int64), v[2].(int64), v[3].(string), v[4].(string), v[5].(int64)})
	}
	return out, err
}
