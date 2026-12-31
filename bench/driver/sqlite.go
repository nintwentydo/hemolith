package main

// SQLite runs inside this program, so there's no network and no server.
// The small C part runs a whole statement in one call from Go and packs the rows into a buffer,
// because crossing from Go to C for every column would cost more than the query.

/*
#cgo CFLAGS: -I/sqlite -O2 -march=x86-64-v3
#cgo LDFLAGS: -L/sqlite -lsqlite3 -lmimalloc -static
#include <sqlite3.h>
#include <mimalloc.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include <sys/mman.h>

// The C library here is musl, whose memory allocator makes threads wait for each other. With it, eight clients sorting
// were no faster than one. Linking mimalloc replaces that allocator for all the C code. This gives it to SQLite by name
// as well, so the build fails if it ever goes missing.
static void *bench_malloc(int n) { return mi_malloc(n); }
static void bench_free(void *p) { mi_free(p); }
static void *bench_realloc(void *p, int n) { return mi_realloc(p, n); }
static int bench_size(void *p) { return (int)mi_usable_size(p); }
static int bench_round(int n) { return (int)mi_good_size(n); }
static int bench_init(void *x) { return SQLITE_OK; }
static void bench_shutdown(void *x) {}
static int use_mimalloc(void) {
	static sqlite3_mem_methods m = { bench_malloc, bench_free, bench_realloc, bench_size, bench_round, bench_init, bench_shutdown, 0 };
	return sqlite3_config(SQLITE_CONFIG_MALLOC, &m);
}

// Linux reads 128 KB around every page that's missing from a mapped file, unless it's told the reads are random.
static int read_randomly(const char *path) {
	FILE *f = fopen("/proc/self/maps", "r");
	if (!f) return 0;
	char line[4400];
	int told = 0;
	while (fgets(line, sizeof line, f)) {
		size_t from, to, n = strlen(line);
		if (n && line[n - 1] == '\n') line[--n] = 0;
		size_t m = strlen(path);
		if (n > m && !strcmp(line + n - m, path) && sscanf(line, "%zx-%zx", &from, &to) == 2)
			told += !madvise((void *)from, to - from, MADV_RANDOM);
	}
	fclose(f);
	return told;
}

typedef struct { unsigned char *p; size_t n, cap; long long rows; } rowbuf;

static int grow(rowbuf *b, size_t more) {
	if (b->n + more <= b->cap) return 1;
	size_t cap = b->cap ? b->cap : 4096;
	while (cap < b->n + more) cap *= 2;
	unsigned char *p = realloc(b->p, cap);
	if (!p) return 0;
	b->p = p; b->cap = cap;
	return 1;
}

// Numbers are bound first, as ?1, ?2 and so on, then up to two texts after them.
// Each column comes back as 8 bytes: the number, or a text's length followed by the text.
static int run_statement(sqlite3_stmt *s, const long long *nums, int nnums,
		const char *t1, int n1, const char *t2, int n2, rowbuf *out) {
	out->n = 0; out->rows = 0;
	for (int i = 0; i < nnums; i++) sqlite3_bind_int64(s, i + 1, nums[i]);
	if (n1 >= 0) sqlite3_bind_text(s, nnums + 1, t1, n1, SQLITE_STATIC);
	if (n2 >= 0) sqlite3_bind_text(s, nnums + 2, t2, n2, SQLITE_STATIC);
	int cols = sqlite3_column_count(s), rc;
	while ((rc = sqlite3_step(s)) == SQLITE_ROW) {
		out->rows++;
		for (int c = 0; c < cols; c++) {
			if (sqlite3_column_type(s, c) == SQLITE_TEXT) {
				const unsigned char *t = sqlite3_column_text(s, c);
				long long n = sqlite3_column_bytes(s, c);
				if (!grow(out, 8 + n)) { rc = SQLITE_NOMEM; goto done; }
				memcpy(out->p + out->n, &n, 8);
				memcpy(out->p + out->n + 8, t, n);
				out->n += 8 + n;
			} else {
				long long v = sqlite3_column_int64(s, c);
				if (!grow(out, 8)) { rc = SQLITE_NOMEM; goto done; }
				memcpy(out->p + out->n, &v, 8);
				out->n += 8;
			}
		}
	}
done:
	;
	int rc2 = sqlite3_reset(s);
	return rc == SQLITE_DONE ? SQLITE_OK : (rc2 ? rc2 : rc);
}
*/
import "C"

import (
	"bufio"
	"bytes"
	"cmp"
	"context"
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime/debug"
	"slices"
	"strconv"
	"strings"
	"sync"
	"unsafe"
)

func init() {
	register(Spec{
		Name: "sqlite", Label: "SQLite 3.55", IsDatabase: true, Embedded: true,
		UnsafeArgs: []string{"-opt", "synchronous=OFF"},
		Asked:      "Each statement is prepared once, inside the client",
		Isolation:  "serialisable (the only one it has): one writer at a time",
		Notes:      []string{"Runs inside the client, so it skips the network."},
	}, func(ctx context.Context, c Config) (DB, error) {
		q, err := readQueries(filepath.Join(c.Settings, "sqlite", "queries.sql"), "-- name: ")
		if err != nil {
			return nil, err
		}
		if rc := C.use_mimalloc(); rc != 0 {
			return nil, fmt.Errorf("choosing a memory allocator: code %d", int(rc))
		}
		pragmas, err := os.ReadFile(filepath.Join(c.Settings, "sqlite", "connection.sql"))
		if err != nil {
			return nil, err
		}
		return &liteDB{cfg: c, queries: q, pragmas: string(pragmas)}, nil
	})
}

type liteDB struct {
	cfg     Config
	queries map[string]string
	pragmas string
	writer  sync.Mutex // writers queue here, in order, instead of sleeping and trying again inside SQLite
}

type liteConn struct {
	h   *C.sqlite3
	buf *C.rowbuf
	st  map[string]*C.sqlite3_stmt
}

// liteOptions are the settings that every connection gets, also the one that loads.
var liteOptions = []string{"synchronous", "mmap_size", "cache_size"}

func (d *liteDB) path() string { return filepath.Join(d.cfg.DataDir, "bench.db") }

func (d *liteDB) open(pragmas string) (*liteConn, error) {
	c := &liteConn{st: map[string]*C.sqlite3_stmt{}, buf: (*C.rowbuf)(C.calloc(1, C.sizeof_rowbuf))}
	p := C.CString(d.path())
	defer C.free(unsafe.Pointer(p))
	if rc := C.sqlite3_open_v2(p, &c.h, C.SQLITE_OPEN_READWRITE|C.SQLITE_OPEN_CREATE|C.SQLITE_OPEN_NOMUTEX, nil); rc != 0 {
		return nil, c.err(rc)
	}
	if err := c.exec(pragmas); err != nil {
		return nil, err
	}
	for _, p := range liteOptions {
		if s := d.cfg.Options[p]; s != "" {
			if err := c.exec("PRAGMA " + p + " = " + s); err != nil {
				return nil, err
			}
		}
	}
	return c, nil
}

func (c *liteConn) err(rc C.int) error {
	return liteError{int(rc), C.GoString(C.sqlite3_errmsg(c.h)), int(C.sqlite3_extended_errcode(c.h))}
}

type liteError struct {
	code     int
	message  string
	extended int
}

func (e liteError) Error() string { return fmt.Sprintf("sqlite %d: %s", e.extended, e.message) }

func (c *liteConn) exec(sql string) error {
	s := C.CString(sql)
	defer C.free(unsafe.Pointer(s))
	if rc := C.sqlite3_exec(c.h, s, nil, nil, nil); rc != 0 {
		return c.err(rc)
	}
	return nil
}

func (c *liteConn) prepare(name, sql string) error {
	s := C.CString(sql)
	defer C.free(unsafe.Pointer(s))
	var st *C.sqlite3_stmt
	if rc := C.sqlite3_prepare_v3(c.h, s, -1, C.SQLITE_PREPARE_PERSISTENT, &st, nil); rc != 0 {
		return fmt.Errorf("%s: %w", name, c.err(rc))
	}
	c.st[name] = st
	return nil
}

func (c *liteConn) close() error {
	for _, s := range c.st {
		C.sqlite3_finalize(s)
	}
	C.free(unsafe.Pointer(c.buf.p))
	C.free(unsafe.Pointer(c.buf))
	if rc := C.sqlite3_close(c.h); rc != 0 {
		return fmt.Errorf("closing: code %d", int(rc))
	}
	return nil
}

// result reads the packed rows. It's only good until the connection's next statement.
type result struct {
	b    []byte
	rows int
}

func (r *result) num() int64 {
	v := int64(binary.LittleEndian.Uint64(r.b))
	r.b = r.b[8:]
	return v
}

func (r *result) text() string {
	n := r.num()
	s := string(r.b[:n])
	r.b = r.b[n:]
	return s
}

func (c *liteConn) run(name string, nums []int64, texts ...string) (result, error) {
	return c.step(c.st[name], nums, texts)
}

func (c *liteConn) step(st *C.sqlite3_stmt, nums []int64, texts []string) (result, error) {
	var np *C.longlong
	if len(nums) > 0 {
		np = (*C.longlong)(unsafe.Pointer(&nums[0]))
	}
	var t [2]*C.char
	n := [2]C.int{-1, -1}
	for i, s := range texts {
		t[i], n[i] = (*C.char)(unsafe.Pointer(unsafe.StringData(s))), C.int(len(s))
	}
	if rc := C.run_statement(st, np, C.int(len(nums)), t[0], n[0], t[1], n[1], c.buf); rc != 0 {
		return result{}, c.err(rc)
	}
	return result{unsafe.Slice((*byte)(unsafe.Pointer(c.buf.p)), int(c.buf.n)), int(c.buf.rows)}, nil
}

func (d *liteDB) Retries() int64 { return 0 }
func (d *liteDB) Close() error   { return nil }

// ---------------------------------------------------------------- loading

func (d *liteDB) Load(ctx context.Context, csvDir string) error {
	os.Setenv("SQLITE_TMPDIR", d.cfg.DataDir)
	debug.SetGCPercent(50)
	// Nothing needs to survive a crash while loading, so saving is off until the end.
	c, err := d.open("PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF; PRAGMA cache_size = -500000; PRAGMA locking_mode = EXCLUSIVE;")
	if err != nil {
		return err
	}
	read := func(name string) (string, error) {
		b, err := os.ReadFile(filepath.Join(d.cfg.Settings, "sqlite", name))
		return string(b), err
	}
	schema, err := read("schema.sql")
	if err != nil {
		return err
	}
	if err := c.exec(schema + "; BEGIN"); err != nil {
		return err
	}
	for _, t := range []struct{ file, sql string }{
		// Column order here is numbers first, then texts, because that's how values are bound.
		{"customers", "INSERT INTO customers (id, joined, email, name, city, note) VALUES (?1, ?2, ?3, ?4, ?5, ?6)"},
		{"products", "INSERT INTO products (id, price, stock, sku, name, category) VALUES (?1, ?2, ?3, ?4, ?5, ?6)"},
		{"orders", "INSERT INTO orders (id, customer, placed_at, total, status, note) VALUES (?1, ?2, ?3, ?4, ?5, ?6)"},
		{"order_lines", "INSERT INTO order_lines (order_id, line, product, quantity, price) VALUES (?1, ?2, ?3, ?4, ?5)"},
		{"people", "INSERT INTO people (id, joined, name, city) VALUES (?1, ?2, ?3, ?4)"},
		{"posts", "INSERT INTO posts (id, author, created_at, text) VALUES (?1, ?2, ?3, ?4)"},
		{"likes", "INSERT INTO likes (person, post, at) VALUES (?1, ?2, ?3)"},
	} {
		if err := c.loadTable(csvDir, t.file, t.sql); err != nil {
			return fmt.Errorf("%s: %w", t.file, err)
		}
	}
	if err := c.loadFriendships(csvDir); err != nil {
		return err
	}
	indexes, err := read("indexes.sql")
	if err != nil {
		return err
	}
	if err := c.exec("COMMIT;" + indexes + "; ANALYZE;"); err != nil {
		return err
	}
	// The rows went in with foreign keys unchecked, so check them all now.
	if err := c.prepare("check", "SELECT count(*) FROM pragma_foreign_key_check"); err != nil {
		return err
	}
	r, err := c.run("check", nil)
	if err != nil {
		return err
	}
	if n := r.num(); n != 0 {
		return fmt.Errorf("%d rows refer to something that doesn't exist", n)
	}
	if err := c.close(); err != nil {
		return err
	}
	if c, err = d.open(d.pragmas); err != nil {
		return err
	}
	return c.close()
}

var textColumns = map[string][]bool{ // which CSV columns are text
	"customers": {false, true, true, true, false, true}, "products": {false, true, true, true, false, false},
	"orders": {false, false, false, true, false, true}, "order_lines": make([]bool, 5),
	"people": {false, true, true, false}, "posts": {false, false, false, true}, "likes": make([]bool, 3),
}

func eachRow(path string, f func(cols [][]byte) error) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	sc := bufio.NewScanner(file)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	sc.Scan() // the header
	var cols [][]byte
	for sc.Scan() {
		cols = cols[:0]
		for line := sc.Bytes(); ; {
			i := bytes.IndexByte(line, ',')
			if i < 0 {
				cols = append(cols, line)
				break
			}
			cols = append(cols, line[:i])
			line = line[i+1:]
		}
		if err := f(cols); err != nil {
			return err
		}
	}
	return sc.Err()
}

func (c *liteConn) loadTable(csvDir, file, sql string) error {
	if err := c.prepare("load", sql); err != nil {
		return err
	}
	st := c.st["load"]
	defer func() { C.sqlite3_finalize(st); delete(c.st, "load") }()
	isText := textColumns[file]
	nums := make([]int64, 0, 8)
	var texts []byte
	var ends []C.int
	return eachRow(filepath.Join(csvDir, file+".csv"), func(cols [][]byte) error {
		nums, texts, ends = nums[:0], texts[:0], ends[:0]
		for i, v := range cols {
			if isText[i] {
				texts = append(texts, v...)
				ends = append(ends, C.int(len(texts)))
				continue
			}
			n, err := strconv.ParseInt(string(v), 10, 64)
			if err != nil {
				return err
			}
			nums = append(nums, n)
		}
		from := C.int(0)
		for i, end := range ends {
			// Copies the text, because Go's memory can't be kept by C after the call.
			C.sqlite3_bind_text(st, C.int(len(nums)+i+1), (*C.char)(unsafe.Pointer(&texts[from])), end-from, C.SQLITE_TRANSIENT)
			from = end
		}
		_, err := c.step(st, nums, nil)
		return err
	})
}

// loadFriendships adds both directions in key order, so the table is packed tightly.
func (c *liteConn) loadFriendships(csvDir string) error {
	type row struct {
		person, friend int32
		since          int64
	}
	n := 0
	if err := eachRow(filepath.Join(csvDir, "friendships.csv"), func([][]byte) error { n++; return nil }); err != nil {
		return err
	}
	all := make([]row, 0, 2*n) // nearly a gigabyte on large, so don't let it grow by copying
	err := eachRow(filepath.Join(csvDir, "friendships.csv"), func(cols [][]byte) error {
		a, err1 := strconv.ParseInt(string(cols[0]), 10, 32)
		b, err2 := strconv.ParseInt(string(cols[1]), 10, 32)
		s, err3 := strconv.ParseInt(string(cols[2]), 10, 64)
		all = append(all, row{int32(a), int32(b), s}, row{int32(b), int32(a), s})
		return errors.Join(err1, err2, err3)
	})
	if err != nil {
		return err
	}
	slices.SortFunc(all, func(x, y row) int {
		if x.person != y.person {
			return int(x.person) - int(y.person)
		}
		return int(x.friend) - int(y.friend)
	})
	if err := c.prepare("load", "INSERT INTO friendships VALUES (?1, ?2, ?3)"); err != nil {
		return err
	}
	st := c.st["load"]
	defer func() { C.sqlite3_finalize(st); delete(c.st, "load") }()
	nums := make([]int64, 3)
	for _, r := range all {
		nums[0], nums[1], nums[2] = int64(r.person), int64(r.friend), r.since
		if _, err := c.step(st, nums, nil); err != nil {
			return err
		}
	}
	return nil
}

type liteCount struct{ names, sql string }

func (d *liteDB) Changes(context.Context) (map[string]int64, error) {
	return d.count([]liteCount{
		{"orders", "SELECT count(*) FROM orders"},
		{"order_lines", "SELECT count(*) FROM order_lines"},
		{"stock", "SELECT sum(stock) FROM products"},
		{"new_orders new_order_total", fmt.Sprintf("SELECT count(*), coalesce(sum(total), 0) FROM orders WHERE id >= %d", newOrderBase)},
		{"new_order_lines new_line_quantity new_line_value new_line_products", fmt.Sprintf("SELECT count(*), coalesce(sum(quantity), 0), "+
			"coalesce(sum(quantity * price), 0), coalesce(sum(quantity * product), 0) FROM order_lines WHERE order_id >= %d", newOrderBase)},
	})
}

func (d *liteDB) Totals(context.Context) (map[string]int64, error) {
	return d.count([]liteCount{
		{"customers", "SELECT count(*) FROM customers"},
		{"products stock", "SELECT count(*), coalesce(sum(stock), 0) FROM products"},
		{"orders order_total", "SELECT count(*), coalesce(sum(total), 0) FROM orders"},
		{"order_lines line_quantity line_value line_products",
			"SELECT count(*), coalesce(sum(quantity), 0), coalesce(sum(quantity * price), 0), " +
				"coalesce(sum(quantity * product), 0) FROM order_lines"},
		{"people", "SELECT count(*) FROM people"},
		{"friendships friend_since_seconds", "SELECT count(*), coalesce(sum(since / 1000), 0) FROM friendships WHERE person < friend"},
		{"posts", "SELECT count(*) FROM posts"},
		{"likes", "SELECT count(*) FROM likes"},
	})
}

func (d *liteDB) Rows(_ context.Context, stock func(product, left int64), line func(order, number, product, quantity, price int64)) error {
	c, err := d.open(d.pragmas)
	if err != nil {
		return err
	}
	defer c.close()
	for name, sql := range map[string]string{"stock": "SELECT id, stock FROM products",
		"lines": fmt.Sprintf("SELECT order_id, line, product, quantity, price FROM order_lines WHERE order_id >= %d", newOrderBase)} {
		if err := c.prepare(name, sql); err != nil {
			return err
		}
	}
	r, err := c.run("stock", nil)
	if err != nil {
		return err
	}
	for range r.rows {
		stock(r.num(), r.num())
	}
	if r, err = c.run("lines", nil); err != nil {
		return err
	}
	for range r.rows {
		line(r.num(), r.num(), r.num(), r.num(), r.num())
	}
	return nil
}

func (d *liteDB) count(questions []liteCount) (map[string]int64, error) {
	c, err := d.open(d.pragmas)
	if err != nil {
		return nil, err
	}
	defer c.close()
	out := map[string]int64{}
	for i, q := range questions {
		name := strconv.Itoa(i)
		if err := c.prepare(name, q.sql); err != nil {
			return nil, err
		}
		r, err := c.run(name, nil)
		if err != nil {
			return nil, err
		}
		for _, n := range strings.Fields(q.names) {
			out[n] = r.num()
		}
	}
	if err := c.prepare("statuses", "SELECT status, count(*), sum(id) FROM orders GROUP BY status"); err != nil {
		return nil, err
	}
	r, err := c.run("statuses", nil)
	for range r.rows {
		addStatus(out, r.text(), r.num(), r.num())
	}
	return out, err
}

// mapping asks Linux how the database file is mapped. In its list, "rr" means it was told that reads are random.
func (d *liteDB) mapping() string {
	ours, answer := false, "not mapped"
	for _, line := range readLines("/proc/self/smaps") {
		if head, _, _ := strings.Cut(line, " "); strings.Contains(head, "-") { // the first line of each mapping starts with its addresses
			ours = strings.HasSuffix(line, d.path())
		}
		if flags, ok := strings.CutPrefix(line, "VmFlags:"); ok && ours {
			if !slices.Contains(strings.Fields(flags), "rr") {
				return "mapped, with Linux's usual reading ahead"
			}
			answer = "mapped, for random reads (MADV_RANDOM)"
		}
	}
	return answer
}

func (d *liteDB) Settings(ctx context.Context) (map[string]string, error) {
	client, err := d.Client(ctx)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	c := client.(*liteClient)
	out := map[string]string{"version": C.GoString(C.sqlite3_libversion()), "database file": d.mapping()}
	for _, p := range []string{"journal_mode", "synchronous", "foreign_keys", "mmap_size", "cache_size", "page_size", "wal_autocheckpoint"} {
		if err := c.prepare(p, "PRAGMA "+p); err != nil {
			return nil, err
		}
		r, err := c.run(p, nil)
		if err != nil {
			return nil, err
		}
		if p == "journal_mode" {
			out[p] = r.text()
		} else {
			out[p] = strconv.FormatInt(r.num(), 10)
		}
	}
	out["synchronous"] = map[string]string{"0": "0 (OFF)", "1": "1 (NORMAL)", "2": "2 (FULL)", "3": "3 (EXTRA)"}[out["synchronous"]]
	return out, nil
}

// ---------------------------------------------------------------- one client

type liteClient struct {
	*liteConn
	db   *liteDB
	sql  bool // answer link questions with one SQL statement each, instead of many small queries
	nums [6]int64
	// For walking the friend graph. mark[p] holds the number of the walk that last reached p, so nothing needs clearing.
	// They take 12 bytes for each person, which is 12 MB a client on the large data, so they wait until a question needs them.
	mark, from []int32
	count      []int32
	walk       int32
	people     int64
}

func (d *liteDB) Client(context.Context) (Client, error) {
	c, err := d.open(d.pragmas)
	if err != nil {
		return nil, err
	}
	for name, sql := range d.queries {
		if err := c.prepare(name, sql); err != nil {
			return nil, err
		}
	}
	if err := c.prepare("last_person", "SELECT max(id) FROM people"); err != nil {
		return nil, err
	}
	r, err := c.run("last_person", nil)
	if err != nil {
		return nil, err
	}
	n := r.num() + 1                                                            // IDs start at 1
	if d.cfg.Options["advice"] != "none" && d.cfg.Options["mmap_size"] != "0" { // that first read mapped the file
		p := C.CString(d.path())
		defer C.free(unsafe.Pointer(p))
		if C.read_randomly(p) == 0 {
			return nil, errors.New("found no mapped file to give advice about")
		}
	}
	return &liteClient{liteConn: c, db: d, sql: d.cfg.Options["links"] == "sql", people: n}, nil
}

func (c *liteClient) Close() error {
	for _, a := range [][]int32{c.mark, c.from, c.count} {
		C.free(unsafe.Pointer(unsafe.SliceData(a)))
	}
	return c.liteConn.close()
}

// perPerson makes a zeroed array with a number for each person. It's C's memory, because Go's collector would let garbage
// grow to match it.
func perPerson(n int64) []int32 { return unsafe.Slice((*int32)(C.calloc(C.size_t(n), 4)), n) }

func (c *liteClient) args(v ...int64) []int64 { return c.nums[:copy(c.nums[:], v)] }

func (c *liteClient) OrderByID(_ context.Context, id int64) (o Order, ok bool, err error) {
	r, err := c.run("order_by_id", c.args(id))
	if err != nil || r.rows == 0 {
		return o, false, err
	}
	return Order{r.num(), r.num(), r.num(), r.text(), r.num(), r.text()}, true, nil
}

func (c *liteClient) CustomerByEmail(_ context.Context, email string) (u Customer, ok bool, err error) {
	r, err := c.run("customer_by_email", nil, email)
	if err != nil || r.rows == 0 {
		return u, false, err
	}
	return Customer{r.num(), r.text(), r.text(), r.text(), r.num(), r.text()}, true, nil
}

// snapshot makes several reads see the same moment.
func (c *liteClient) snapshot(f func() error) error {
	if _, err := c.run("begin_read", nil); err != nil {
		return err
	}
	err := f()
	_, end := c.run("commit", nil)
	return errors.Join(err, end)
}

func (c *liteClient) CustomerOrders(_ context.Context, id int64) (out CustomerOrders, ok bool, err error) {
	err = c.snapshot(func() error {
		r, err := c.run("customer_name", c.args(id))
		if err != nil || r.rows == 0 {
			return err
		}
		out.Name, ok = r.text(), true
		if r, err = c.run("newest_orders", c.args(id)); err != nil {
			return err
		}
		for range r.rows {
			out.Orders = append(out.Orders, OrderBrief{r.num(), r.num(), r.text(), r.num()})
		}
		return nil
	})
	return
}

func (c *liteClient) ProductsByCategory(context.Context) (out []Category, err error) {
	r, err := c.run("products_by_category", nil)
	for range r.rows {
		out = append(out, Category{r.text(), r.num(), r.num(), r.num(), r.num()})
	}
	return out, err
}

// write runs f as one transaction. Returning keep=false undoes it.
func (c *liteClient) write(f func() (keep bool, err error)) error {
	c.db.writer.Lock()
	defer c.db.writer.Unlock()
	if _, err := c.run("begin", nil); err != nil {
		return err
	}
	keep, err := f()
	if err == nil && keep {
		if _, err = c.run("commit", nil); err == nil {
			return nil
		}
	}
	if C.sqlite3_get_autocommit(c.h) == 0 {
		if _, undo := c.run("rollback", nil); undo != nil {
			return errors.Join(err, undo)
		}
	}
	var le liteError
	errors.As(err, &le)
	switch le.extended {
	case C.SQLITE_CONSTRAINT_FOREIGNKEY:
		return errNoCustomer
	case C.SQLITE_CONSTRAINT_PRIMARYKEY:
		return errIDTaken
	}
	return err
}

func (c *liteClient) InsertOrder(_ context.Context, o Order) error {
	return c.write(func() (bool, error) {
		_, err := c.run("insert_order", c.args(o.ID, o.Customer, o.PlacedAt, o.Total), o.Status, o.Note)
		return true, err
	})
}

func (c *liteClient) PlaceOrder(_ context.Context, o Order, items []Item) (total int64, ok bool, err error) {
	var prices [5]int64
	err = c.write(func() (bool, error) {
		for i, it := range items {
			r, err := c.run("take_stock", c.args(it.Product, it.Quantity))
			if err != nil || r.rows == 0 {
				return false, err
			}
			prices[i] = r.num()
			total += prices[i] * it.Quantity
		}
		if _, err := c.run("insert_order", c.args(o.ID, o.Customer, o.PlacedAt, total), o.Status, o.Note); err != nil {
			return false, err
		}
		for i, it := range items {
			if _, err := c.run("insert_line", c.args(o.ID, int64(i+1), it.Product, it.Quantity, prices[i])); err != nil {
				return false, err
			}
		}
		ok = true
		return true, nil
	})
	return total, ok && err == nil, err
}

func (c *liteClient) UpdateOrder(_ context.Context, id int64, status string) (ok bool, err error) {
	err = c.write(func() (bool, error) {
		_, err := c.run("update_order", c.args(id), status)
		ok = C.sqlite3_changes(c.h) == 1
		return ok, err
	})
	return
}

func (c *liteClient) DeleteOrder(_ context.Context, id int64) (ok bool, err error) {
	err = c.write(func() (bool, error) {
		_, err := c.run("delete_order", c.args(id))
		ok = C.sqlite3_changes(c.h) == 1
		return ok, err
	})
	return
}

// friends returns a person's friends. The slice is only good until the next statement.
func (c *liteClient) friends(person, since int64) ([]int64, error) {
	var r result
	var err error
	if since == 0 {
		r, err = c.run("friends", c.args(person))
	} else {
		r, err = c.run("friends_since", c.args(person, since))
	}
	if err != nil || r.rows == 0 {
		return nil, err
	}
	return unsafe.Slice((*int64)(unsafe.Pointer(&r.b[0])), r.rows), nil
}

func (c *liteClient) newWalk() int32 {
	if c.mark == nil {
		c.mark, c.from = perPerson(c.people), perPerson(c.people)
	}
	if c.walk > 1<<30 {
		clear(c.mark)
		c.walk = 0
	}
	c.walk += 2 // routes use two numbers, one for each end
	return c.walk
}

func (c *liteClient) FriendsOfFriends(_ context.Context, person int64) (out []Suggestion, err error) {
	if c.sql {
		r, err := c.run("sql_friends_of_friends", c.args(person))
		for range r.rows {
			out = append(out, Suggestion{r.num(), r.num()})
		}
		return out, err
	}
	err = c.snapshot(func() error {
		got, err := c.friends(person, 0)
		if err != nil {
			return err
		}
		mine := slices.Clone(got)
		if c.count == nil {
			c.count = perPerson(c.people)
		}
		var seen []int64
		for _, f := range mine {
			theirs, err := c.friends(f, 0)
			if err != nil {
				return err
			}
			for _, p := range theirs {
				if c.count[p] == 0 {
					seen = append(seen, p)
				}
				c.count[p]++
			}
		}
		c.count[person] = 0
		for _, f := range mine {
			c.count[f] = 0
		}
		for _, p := range seen {
			n := int64(c.count[p])
			c.count[p] = 0
			if n == 0 {
				continue
			}
			before := func(a, b Suggestion) int {
				if a.Shared != b.Shared {
					return int(b.Shared - a.Shared)
				}
				return int(a.Person - b.Person)
			}
			s := Suggestion{p, n}
			if len(out) == 20 && before(s, out[19]) > 0 {
				continue
			}
			i, _ := slices.BinarySearchFunc(out, s, before)
			if out = slices.Insert(out, i, s); len(out) > 20 {
				out = out[:20]
			}
		}
		return nil
	})
	return
}

func (c *liteClient) Reachable3(ctx context.Context, person int64) (total int64, err error) {
	if c.sql {
		r, err := c.run("sql_reachable_3", c.args(person))
		if err != nil {
			return 0, err
		}
		return r.num(), nil
	}
	err = c.snapshot(func() error {
		walk := c.newWalk()
		c.mark[person] = walk
		ring := []int64{person}
		for range 3 {
			var next []int64
			for _, p := range ring {
				fs, err := c.friends(p, 0)
				if err != nil {
					return err
				}
				for _, f := range fs {
					if c.mark[f] != walk {
						c.mark[f] = walk
						next = append(next, f)
					}
				}
			}
			total += int64(len(next))
			ring = next
			if ctx.Err() != nil {
				return ctx.Err()
			}
		}
		return nil
	})
	return
}

func (c *liteClient) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	return c.FilteredRoute(ctx, from, to, 0)
}

// FilteredRoute searches from both ends, always growing the smaller side, and stops at the first person both have reached.
func (c *liteClient) FilteredRoute(ctx context.Context, from, to, since int64) (route []int64, err error) {
	err = c.snapshot(func() error {
		walk := c.newWalk()
		side := [2]int32{walk, walk + 1}
		c.mark[from], c.from[from] = side[0], 0
		c.mark[to], c.from[to] = side[1], 0
		ring := [2][]int64{{from}, {to}}
		for len(ring[0]) > 0 && len(ring[1]) > 0 {
			s := 0
			if len(ring[1]) < len(ring[0]) {
				s = 1
			}
			var next []int64
			for _, p := range ring[s] {
				fs, err := c.friends(p, since)
				if err != nil {
					return err
				}
				for _, f := range fs {
					switch c.mark[f] {
					case side[s]:
					case side[1-s]:
						// p and f join the two halves. Every person in the other half was reached by a shortest
						// way, and its outer ring is the nearest part we could have touched, so this is shortest.
						a, b := p, f
						if s == 1 {
							a, b = f, p
						}
						for x := a; x != 0; x = int64(c.from[x]) {
							route = append(route, x)
						}
						slices.Reverse(route)
						for x := b; x != 0; x = int64(c.from[x]) {
							route = append(route, x)
						}
						return nil
					default:
						c.mark[f], c.from[f] = side[s], int32(p)
						next = append(next, f)
					}
				}
			}
			ring[s] = next
			if ctx.Err() != nil {
				return ctx.Err()
			}
		}
		return nil
	})
	return
}

type post struct{ at, id int64 }

// newerPost sorts posts newest first. If times tie, the highest ID goes first. It's a variable so that plant.go can break it.
var newerPost = func(a, b post) int { return cmp.Or(cmp.Compare(b.at, a.at), cmp.Compare(b.id, a.id)) }

func (c *liteClient) FriendFeed(_ context.Context, person int64) (out []FeedItem, err error) {
	err = c.snapshot(func() error {
		var best []post
		if c.sql {
			r, err := c.run("sql_friend_feed", c.args(person))
			if err != nil {
				return err
			}
			for range r.rows {
				id := r.num()
				best = append(best, post{r.num(), id})
			}
		} else {
			got, err := c.friends(person, 0)
			if err != nil {
				return err
			}
			for _, f := range slices.Clone(got) {
				r, err := c.run("newest_posts", c.args(f))
				if err != nil {
					return err
				}
				for range r.rows {
					id := r.num()
					p := post{r.num(), id}
					if len(best) == 10 && newerPost(p, best[9]) > 0 {
						break
					}
					i, _ := slices.BinarySearchFunc(best, p, newerPost)
					if best = slices.Insert(best, i, p); len(best) > 10 {
						best = best[:10]
					}
				}
			}
		}
		for _, p := range best {
			r, err := c.run("post", c.args(p.id))
			if err != nil {
				return err
			}
			out = append(out, FeedItem{p.id, p.at, r.num(), r.text(), r.text(), r.num()})
		}
		return nil
	})
	return
}
