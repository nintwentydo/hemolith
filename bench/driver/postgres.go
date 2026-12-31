package main

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

var pgPort = port(25432)

func init() {
	register(Spec{
		Name: "postgres", Label: "PostgreSQL 18", IsDatabase: true,
		Image: "postgres@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5",
		Prepare: []Step{{Entrypoint: "initdb", Args: []string{"-D", "/data/pg", "-U", "bench", "--auth=trust", "--encoding=UTF8",
			"--locale-provider=builtin", "--locale=C.UTF-8"}}},
		Entrypoint: "postgres", Args: []string{"-c", "config_file=/settings/postgres/postgresql.conf", "-c", "port=" + pgPort},
		Env:        map[string]string{"PGDATA": "/data/pg"},
		UnsafeArgs: []string{"-c", "fsync=off"},
		LogDirs:    []string{"pg/pg_wal"},
		Asked:      "Each statement is prepared once, and then only sent by name with its values",
		Isolation:  "read committed (its default)",
	}, openPostgres)
}

type pgDB struct {
	cfg     Config
	queries map[string]string
	retries atomic.Int64
}

func openPostgres(_ context.Context, c Config) (DB, error) {
	// The library we use takes settings from PGOPTIONS and others like it. Then Postgres wouldn't run the way the results say.
	for _, v := range os.Environ() {
		if name, _, _ := strings.Cut(v, "="); strings.HasPrefix(name, "PG") {
			os.Unsetenv(name)
		}
	}
	q, err := readQueries(filepath.Join(c.Settings, "postgres", "queries.sql"), "-- name: ")
	return &pgDB{cfg: c, queries: q}, err
}

// readQueries splits a file of named queries. A line starting with mark names the query that follows it.
func readQueries(path, mark string) (map[string]string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	comment := strings.Fields(mark)[0]
	name := ""
	for _, line := range strings.Split(string(raw), "\n") {
		if n, ok := strings.CutPrefix(line, mark); ok {
			name = strings.TrimSpace(n)
			continue
		}
		if name != "" && !strings.HasPrefix(line, comment) {
			out[name] += line + "\n"
		}
	}
	for n := range out {
		out[n] = strings.TrimSuffix(strings.TrimSpace(out[n]), ";")
	}
	return out, nil
}

func (d *pgDB) config() (*pgx.ConnConfig, error) {
	cfg, err := pgx.ParseConfig("postgres://bench@127.0.0.1:" + pgPort + "/postgres?sslmode=disable")
	if err != nil {
		return nil, err
	}
	if level := d.cfg.Options["isolation"]; level != "" {
		cfg.RuntimeParams["default_transaction_isolation"] = level
	}
	if mode := d.cfg.Options["plan"]; mode != "" { // to compare: auto, force_custom_plan or force_generic_plan
		cfg.RuntimeParams["plan_cache_mode"] = mode
	}
	return cfg, nil
}

func (d *pgDB) connect(ctx context.Context) (*pgx.Conn, error) {
	cfg, err := d.config()
	if err != nil {
		return nil, err
	}
	return pgx.ConnectConfig(ctx, cfg)
}

func (d *pgDB) Client(ctx context.Context) (Client, error) {
	conn, err := d.connect(ctx)
	if err != nil {
		return nil, err
	}
	for name, sql := range d.queries {
		if _, err := conn.Prepare(ctx, name, sql); err != nil {
			return nil, fmt.Errorf("preparing %s: %w", name, err)
		}
	}
	return &pgClient{db: d, conn: conn}, nil
}

func (d *pgDB) Retries() int64 { return d.retries.Load() }
func (d *pgDB) Close() error   { return nil }

func (d *pgDB) Load(ctx context.Context, csvDir string) error {
	conn, err := d.connect(ctx)
	if err != nil {
		return err
	}
	defer conn.Close(ctx)
	read := func(name string) (string, error) {
		b, err := os.ReadFile(filepath.Join(d.cfg.Settings, "postgres", name))
		return string(b), err
	}
	schema, err := read("schema.sql")
	if err != nil {
		return err
	}
	functions, err := read("functions.sql")
	if err != nil {
		return err
	}
	if _, err := conn.Exec(ctx, schema); err != nil {
		return fmt.Errorf("schema: %w", err)
	}
	if _, err := conn.Exec(ctx, functions); err != nil {
		return fmt.Errorf("functions: %w", err)
	}
	copyIn := func(table, file string) string {
		return fmt.Sprintf("COPY %s FROM '/csv/%s.csv' (FORMAT csv, HEADER true)", table, file)
	}
	first := []string{
		copyIn("customers", "customers"), copyIn("products", "products"), copyIn("orders", "orders"),
		copyIn("order_lines", "order_lines"), copyIn("people", "people"), copyIn("posts", "posts"), copyIn("likes", "likes"),
		// Rows sit next to the other friendships of the same person.
		"CREATE UNLOGGED TABLE loading (a bigint, b bigint, since bigint); " + copyIn("loading", "friendships") +
			"; INSERT INTO friendships SELECT * FROM (SELECT a, b, since FROM loading UNION ALL SELECT b, a, since FROM loading) x ORDER BY 1, 2; DROP TABLE loading",
	}
	if err := d.runGroup(ctx, first); err != nil {
		return err
	}
	indexes, err := read("indexes.sql")
	if err != nil {
		return err
	}
	for _, group := range strings.Split(indexes, "\n\n") {
		var statements []string
		for _, line := range strings.Split(group, "\n") {
			if line != "" && !strings.HasPrefix(line, "--") {
				statements = append(statements, line)
			}
		}
		if err := d.runGroup(ctx, statements); err != nil {
			return err
		}
	}
	return d.trimLog(ctx, conn)
}

// trimLog gets rid of the gigabytes of spare log files that loading leaves behind, because every timed copy would carry them.
// Postgres only drops a spare file once it has been used, so use them up, a file at a time.
func (d *pgDB) trimLog(ctx context.Context, conn *pgx.Conn) error {
	for range 40 {
		for range 50 {
			if _, err := conn.Exec(ctx, "SELECT pg_logical_emit_message(false, 'spare', ''), pg_switch_wal()"); err != nil {
				return err
			}
		}
		if _, err := conn.Exec(ctx, "CHECKPOINT"); err != nil {
			return err
		}
		var left int64
		if err := conn.QueryRow(ctx, "SELECT sum(size)::bigint FROM pg_ls_waldir()").Scan(&left); err != nil {
			return err
		}
		if left < 1800<<20 { // min_wal_size, and the 800 MB this loop has just used
			return nil
		}
	}
	return nil
}

// runGroup runs statements four at a time.
func (d *pgDB) runGroup(ctx context.Context, statements []string) error {
	jobs := make(chan string)
	errs := make(chan error, len(statements)+4)
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			conn, err := d.connect(ctx)
			if err != nil {
				errs <- err
				for range jobs {
				}
				return
			}
			defer conn.Close(ctx)
			for sql := range jobs {
				if _, err := conn.Exec(ctx, sql); err != nil {
					errs <- fmt.Errorf("%s: %w", sql, err)
				}
			}
		})
	}
	for _, s := range statements {
		jobs <- s
	}
	close(jobs)
	wg.Wait()
	close(errs)
	var all []error
	for e := range errs {
		all = append(all, e)
	}
	return errors.Join(all...)
}

type pgCount struct {
	sql   string
	names []string
}

func (d *pgDB) Changes(ctx context.Context) (map[string]int64, error) {
	return d.count(ctx, []pgCount{
		{"SELECT count(*) FROM orders", []string{"orders"}},
		{"SELECT count(*) FROM order_lines", []string{"order_lines"}},
		{"SELECT sum(stock)::bigint FROM products", []string{"stock"}},
		{fmt.Sprintf("SELECT count(*), coalesce(sum(total), 0)::bigint FROM orders WHERE id >= %d", newOrderBase), []string{"new_orders", "new_order_total"}},
		{fmt.Sprintf("SELECT count(*), coalesce(sum(quantity), 0)::bigint, coalesce(sum(quantity * price), 0)::bigint, "+
			"coalesce(sum(quantity * product), 0)::bigint FROM order_lines WHERE order_id >= %d", newOrderBase),
			[]string{"new_order_lines", "new_line_quantity", "new_line_value", "new_line_products"}},
	})
}

// Adding up no rows gives NULL, and `delete_order` can empty the tiny data, so every sum falls back to 0.
func (d *pgDB) Totals(ctx context.Context) (map[string]int64, error) {
	return d.count(ctx, []pgCount{
		{"SELECT count(*) FROM customers", []string{"customers"}},
		{"SELECT count(*), coalesce(sum(stock), 0)::bigint FROM products", []string{"products", "stock"}},
		{"SELECT count(*), coalesce(sum(total), 0)::bigint FROM orders", []string{"orders", "order_total"}},
		{"SELECT count(*), coalesce(sum(quantity), 0)::bigint, coalesce(sum(quantity * price), 0)::bigint, " +
			"coalesce(sum(quantity * product), 0)::bigint FROM order_lines",
			[]string{"order_lines", "line_quantity", "line_value", "line_products"}},
		{"SELECT count(*) FROM people", []string{"people"}},
		{"SELECT count(*), coalesce(sum(since / 1000), 0)::bigint FROM friendships WHERE person < friend", []string{"friendships", "friend_since_seconds"}},
		{"SELECT count(*) FROM posts", []string{"posts"}},
		{"SELECT count(*) FROM likes", []string{"likes"}},
	})
}

func (d *pgDB) Rows(ctx context.Context, stock func(product, left int64), line func(order, number, product, quantity, price int64)) error {
	conn, err := d.connect(ctx)
	if err != nil {
		return err
	}
	defer conn.Close(ctx)
	rows, _ := conn.Query(ctx, "SELECT id, stock FROM products") // ForEachRow gives this error too
	var order, number, product, n, price int64
	if _, err = pgx.ForEachRow(rows, []any{&product, &n}, func() error { stock(product, n); return nil }); err != nil {
		return err
	}
	rows, _ = conn.Query(ctx, "SELECT order_id, line, product, quantity, price FROM order_lines WHERE order_id >= $1", newOrderBase)
	_, err = pgx.ForEachRow(rows, []any{&order, &number, &product, &n, &price}, func() error { line(order, number, product, n, price); return nil })
	return err
}

func (d *pgDB) count(ctx context.Context, questions []pgCount) (map[string]int64, error) {
	conn, err := d.connect(ctx)
	if err != nil {
		return nil, err
	}
	defer conn.Close(ctx)
	out := map[string]int64{}
	for _, q := range questions {
		vals := make([]int64, len(q.names))
		into := make([]any, len(vals))
		for i := range vals {
			into[i] = &vals[i]
		}
		if err := conn.QueryRow(ctx, q.sql).Scan(into...); err != nil {
			return nil, err
		}
		for i, n := range q.names {
			out[n] = vals[i]
		}
	}
	rows, err := conn.Query(ctx, "SELECT status, count(*), sum(id)::bigint FROM orders GROUP BY status")
	if err != nil {
		return nil, err
	}
	var status string
	var orders, ids int64
	_, err = pgx.ForEachRow(rows, []any{&status, &orders, &ids}, func() error { addStatus(out, status, orders, ids); return nil })
	return out, err
}

func (d *pgDB) Settings(ctx context.Context) (map[string]string, error) {
	conn, err := d.connect(ctx)
	if err != nil {
		return nil, err
	}
	defer conn.Close(ctx)
	rows, err := conn.Query(ctx, `SELECT name, current_setting(name) FROM pg_settings WHERE name IN (
		'server_version', 'fsync', 'synchronous_commit', 'full_page_writes', 'wal_sync_method', 'data_checksums',
		'default_transaction_isolation', 'shared_buffers', 'effective_cache_size', 'work_mem', 'random_page_cost',
		'jit', 'max_wal_size', 'io_method')`)
	if err != nil {
		return nil, err
	}
	out := map[string]string{}
	var k, v string
	_, err = pgx.ForEachRow(rows, []any{&k, &v}, func() error { out[k] = v; return nil })
	return out, err
}

type pgClient struct {
	db   *pgDB
	conn *pgx.Conn
}

func (c *pgClient) Close() error { return c.conn.Close(context.Background()) }

func found(err error) (bool, error) {
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	return err == nil, orBad(err)
}

// orBad says so if an answer came and isn't one: too few rows or too many, or nothing in place of a number.
func orBad(err error) error {
	var column pgx.ScanArgError
	if errors.Is(err, pgx.ErrNoRows) || errors.Is(err, pgx.ErrTooManyRows) || errors.As(err, &column) {
		return fmt.Errorf("%w: %w", errBadAnswer, err)
	}
	return err
}

func (c *pgClient) OrderByID(ctx context.Context, id int64) (o Order, ok bool, err error) {
	ok, err = found(c.conn.QueryRow(ctx, "order_by_id", id).Scan(&o.ID, &o.Customer, &o.PlacedAt, &o.Status, &o.Total, &o.Note))
	return
}

func (c *pgClient) CustomerByEmail(ctx context.Context, email string) (u Customer, ok bool, err error) {
	ok, err = found(c.conn.QueryRow(ctx, "customer_by_email", email).Scan(&u.ID, &u.Email, &u.Name, &u.City, &u.Joined, &u.Note))
	return
}

func (c *pgClient) CustomerOrders(ctx context.Context, id int64) (out CustomerOrders, ok bool, err error) {
	rows, err := c.conn.Query(ctx, "customer_orders", id)
	if err != nil {
		return
	}
	var order, at, total *int64
	var status *string
	_, err = pgx.ForEachRow(rows, []any{&out.Name, &order, &at, &status, &total}, func() error {
		ok = true
		if order != nil {
			out.Orders = append(out.Orders, OrderBrief{*order, *at, *status, *total})
		}
		return nil
	})
	return
}

func (c *pgClient) ProductsByCategory(ctx context.Context) (out []Category, err error) {
	rows, err := c.conn.Query(ctx, "products_by_category")
	if err != nil {
		return nil, err
	}
	var g Category
	_, err = pgx.ForEachRow(rows, []any{&g.Name, &g.Products, &g.Stock, &g.Lowest, &g.Highest}, func() error {
		out = append(out, g)
		return nil
	})
	return
}

func sqlState(err error) string {
	var pe *pgconn.PgError
	if errors.As(err, &pe) {
		return pe.Code
	}
	return ""
}

// write runs f again when Postgres says the transaction should be retried, and sorts out what an error means.
func (c *pgClient) write(ctx context.Context, f func() error) error {
	for {
		err := f()
		switch code := sqlState(err); {
		case err == nil:
			return nil
		case code == "40001" || code == "40P01": // couldn't serialise, or a deadlock
			c.db.retries.Add(1)
			if ctx.Err() != nil {
				return ctx.Err()
			}
		case code == "23503":
			return errNoCustomer
		case code == "23505":
			return errIDTaken
		case code != "":
			return err // the server refused it, so nothing was saved
		default:
			return fmt.Errorf("%w: %w", errUnknown, err)
		}
	}
}

func (c *pgClient) InsertOrder(ctx context.Context, o Order) error {
	return c.write(ctx, func() error {
		_, err := c.conn.Exec(ctx, "insert_order", o.ID, o.Customer, o.PlacedAt, o.Status, o.Total, o.Note)
		return err
	})
}

func (c *pgClient) PlaceOrder(ctx context.Context, o Order, items []Item) (total int64, ok bool, err error) {
	products, quantities := make([]int64, len(items)), make([]int64, len(items))
	for i, it := range items {
		products[i], quantities[i] = it.Product, it.Quantity
	}
	err = c.write(ctx, func() error {
		return c.conn.QueryRow(ctx, "place_order", o.ID, o.Customer, o.PlacedAt, o.Status, o.Note, products, quantities).Scan(&total)
	})
	if sqlState(err) == "HM001" {
		return 0, false, nil
	}
	return total, err == nil, err
}

func (c *pgClient) UpdateOrder(ctx context.Context, id int64, status string) (ok bool, err error) {
	err = c.write(ctx, func() error {
		tag, err := c.conn.Exec(ctx, "update_order", id, status)
		ok = tag.RowsAffected() == 1
		return err
	})
	return
}

func (c *pgClient) DeleteOrder(ctx context.Context, id int64) (ok bool, err error) {
	err = c.write(ctx, func() error {
		tag, err := c.conn.Exec(ctx, "delete_order", id)
		ok = tag.RowsAffected() == 1
		return err
	})
	return
}

func (c *pgClient) FriendsOfFriends(ctx context.Context, person int64) (out []Suggestion, err error) {
	rows, err := c.conn.Query(ctx, "friends_of_friends", person)
	if err != nil {
		return nil, err
	}
	var s Suggestion
	_, err = pgx.ForEachRow(rows, []any{&s.Person, &s.Shared}, func() error { out = append(out, s); return nil })
	return
}

func (c *pgClient) Reachable3(ctx context.Context, person int64) (int64, error) {
	rows, _ := c.conn.Query(ctx, "reachable_3", person) // the next line gives this error too
	n, err := pgx.CollectExactlyOneRow(rows, pgx.RowTo[int64])
	return n, orBad(err)
}

func (c *pgClient) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	return c.FilteredRoute(ctx, from, to, 0)
}

func (c *pgClient) FilteredRoute(ctx context.Context, from, to, since int64) (route []int64, err error) {
	err = c.conn.QueryRow(ctx, "route", from, to, since).Scan(&route)
	return
}

func (c *pgClient) FriendFeed(ctx context.Context, person int64) (out []FeedItem, err error) {
	rows, err := c.conn.Query(ctx, "friend_feed", person)
	if err != nil {
		return nil, err
	}
	var f FeedItem
	_, err = pgx.ForEachRow(rows, []any{&f.Post, &f.CreatedAt, &f.Author, &f.AuthorName, &f.Text, &f.Likes}, func() error {
		out = append(out, f)
		return nil
	})
	return
}
