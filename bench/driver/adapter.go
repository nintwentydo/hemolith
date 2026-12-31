package main

// This file is the whole contract between the harness and a database.
// To add a database, write one new file that calls register from init. Nothing else changes.

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
)

type Order struct {
	ID, Customer, PlacedAt int64
	Status                 string
	Total                  int64
	Note                   string
}

type Customer struct {
	ID          int64
	Email, Name string
	City        string
	Joined      int64
	Note        string
}

type OrderBrief struct {
	ID, PlacedAt int64
	Status       string
	Total        int64
}

type CustomerOrders struct {
	Name   string
	Orders []OrderBrief
}

type Category struct {
	Name                             string
	Products, Stock, Lowest, Highest int64
}

type Suggestion struct{ Person, Shared int64 }

type FeedItem struct {
	Post, CreatedAt, Author int64
	AuthorName, Text        string
	Likes                   int64
}

// Item is one line of a new order. The database supplies the price.
type Item struct{ Product, Quantity int64 }

// Client is one connection, used by one goroutine at a time.
//
// The found results are false when the row doesn't exist. An error always means "not done":
// an adapter must never return an error for a write that was saved, unless it can't tell,
// in which case it wraps errUnknown.
type Client interface {
	OrderByID(ctx context.Context, id int64) (Order, bool, error)
	CustomerByEmail(ctx context.Context, email string) (Customer, bool, error)
	CustomerOrders(ctx context.Context, customer int64) (CustomerOrders, bool, error)
	ProductsByCategory(ctx context.Context) ([]Category, error)

	InsertOrder(ctx context.Context, o Order) error
	// PlaceOrder takes stock, saves the order and its lines, and returns the total it worked out.
	// ok is false, and nothing has changed, when a product is short.
	// Items are sorted by product, with no product twice.
	PlaceOrder(ctx context.Context, o Order, items []Item) (total int64, ok bool, err error)
	UpdateOrder(ctx context.Context, id int64, status string) (found bool, err error)
	DeleteOrder(ctx context.Context, id int64) (found bool, err error)

	FriendsOfFriends(ctx context.Context, person int64) ([]Suggestion, error)
	Reachable3(ctx context.Context, person int64) (int64, error)
	// ShortestRoute returns nil when there is no route.
	ShortestRoute(ctx context.Context, from, to int64) ([]int64, error)
	FilteredRoute(ctx context.Context, from, to, since int64) ([]int64, error)
	FriendFeed(ctx context.Context, person int64) ([]FeedItem, error)

	Close() error
}

// DB is an open database.
type DB interface {
	Client(ctx context.Context) (Client, error)
	// Load fills an empty database from the CSV files. It runs after Spec.Prepare.
	Load(ctx context.Context, csvDir string) error
	// Totals counts and sums everything stored, using the names in oracle.py. It must read the rows, not its own statistics.
	Totals(ctx context.Context) (map[string]int64, error)
	// Changes is quicker, for after writing to the large data: how many orders and order lines there are, how much stock is left,
	// how many orders have each status, and the same sums as Totals over only the orders from newOrderBase up, with names starting "new_".
	Changes(ctx context.Context) (map[string]int64, error)
	// Rows reads the stock of every product, and every line of the orders from newOrderBase up.
	Rows(ctx context.Context, stock func(product, left int64), line func(order, number, product, quantity, price int64)) error
	// Settings reads settings back from the running database, durability first.
	Settings(ctx context.Context) (map[string]string, error)
	// Retries is how many times any client has had to run a write again.
	Retries() int64
	Close() error
}

// Config is what an adapter is given when it opens.
type Config struct {
	DataDir  string // the database's own folder, for one that runs inside the client
	PoolDir  string // the expected answers, for the two stand-ins that aren't databases
	Clients  int
	Settings string // bench/settings
	Options  map[string]string
	Timed    bool   // this is the part that gets timed, so nothing may check more than it has to
	Disk     string // major:minor of the disk that the database is on, to see how busy it was when the server stopped answering
}

// Step is a command run in a throwaway container, before the server starts.
type Step struct {
	Entrypoint string   `json:"entrypoint,omitempty"`
	Args       []string `json:"args"`
}

// Spec tells bench.py how to run the server. Inside every container the database's folder is /data,
// the CSV files are /csv, and bench/settings is /settings.
type Spec struct {
	Name       string            `json:"name"`
	Label      string            `json:"label"`
	IsDatabase bool              `json:"is_database"`
	Image      string            `json:"image,omitempty"`    // pinned by digest. "self" is this program
	Embedded   bool              `json:"embedded,omitempty"` // runs inside the client, which then gets the memory cap
	Entrypoint string            `json:"entrypoint,omitempty"`
	Args       []string          `json:"args,omitempty"`
	Env        map[string]string `json:"env,omitempty"`
	Prepare    []Step            `json:"prepare,omitempty"`
	NeedsPool  bool              `json:"needs_pool,omitempty"`  // the server reads the expected answers
	LogDirs    []string          `json:"log_dirs,omitempty"`    // files or folders under /data, and `*` and `?` work. These get real copies, not clones
	PlainCSV   bool              `json:"plain_csv,omitempty"`   // also wants the CSV files without their header line
	UnsafeArgs []string          `json:"unsafe_args,omitempty"` // turns saving off, to prove the safety check notices
	// For a server that's built from this repository: its package, which goes in the container as /program, and the file under /data
	// that has the password. The driver gets that in BENCH_PASSWORD.
	Program      string `json:"program,omitempty"`
	PasswordFile string `json:"password_file,omitempty"`
	// For a second way of asking a database that's described already: that one's name. Both ask the same server, with the same data in it.
	SameServerAs string `json:"same_server_as,omitempty"`
	// Stopping leaves its log as it is, and starting goes through it and clears it. So after loading it's started once more.
	StartClearsLog bool              `json:"start_clears_log,omitempty"`
	Cannot         map[string]string `json:"cannot,omitempty"` // workloads it can't do yet, and why
	Asked          string            `json:"asked"`            // how a question gets to it
	Isolation      string            `json:"isolation"`
	Notes          []string          `json:"notes,omitempty"`
}

type adapter struct {
	spec Spec
	open func(ctx context.Context, c Config) (DB, error)
}

var adapters = map[string]adapter{}

func register(s Spec, open func(ctx context.Context, c Config) (DB, error)) {
	adapters[s.Name] = adapter{s, open}
}

func adapterNames() []string {
	var out []string
	for n := range adapters {
		out = append(out, n)
	}
	sort.Strings(out)
	return out
}

func openDB(ctx context.Context, name string, c Config) (DB, error) {
	a, ok := adapters[name]
	if !ok {
		return nil, fmt.Errorf("unknown database %q; there are %v", name, adapterNames())
	}
	return a.open(ctx, c)
}

// addStatus records how many orders have a status, and those orders' IDs added up. The IDs show when the wrong order was changed.
func addStatus(out map[string]int64, status string, orders, ids int64) {
	out["orders "+status] += orders
	out["order_ids "+status] += ids
}

// errUnknown marks a write that may or may not have been saved.
var errUnknown = errors.New("the outcome of this write is unknown")

// errBadAnswer marks an answer that came and isn't one, such as no row where there has to be one, or nothing in place of a number. That's a wrong answer,
// and not a request that failed.
var errBadAnswer = errors.New("the answer isn't one")

// orWrong says what's wrong with such an answer.
func orWrong(wrong string, err error) (string, error) {
	if errors.Is(err, errBadAnswer) {
		return err.Error(), nil
	}
	return wrong, err
}

// errNoCustomer is returned when an order names a customer that doesn't exist.
var errNoCustomer = errors.New("no such customer")

// errIDTaken is returned when there's an order with that ID already.
var errIDTaken = errors.New("that ID is taken")

// Every usual port is below 32768, because Linux hands out higher ones to any program that doesn't mind which it gets.
//
// port moves a server's usual port by PORT_SHIFT, so that a check can run a second server beside a timed run.
func port(usual int) string {
	shift, _ := strconv.Atoi(os.Getenv("PORT_SHIFT"))
	return strconv.Itoa(usual + shift)
}
