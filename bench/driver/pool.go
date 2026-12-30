package main

// The expected answers, as written by oracle.py. One JSON object per line: {"q": [...], "a": ...}.

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"hash/maphash"
	"io"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"syscall"
)

type PoolRow[A any] struct {
	N1, N2, N3 int64  // number arguments, in order
	S          string // the text argument
	Found      bool
	Answer     A
}

// Points holds the questions there are most of. Keeping every answer would take hundreds of megabytes, and SQLite would pay for
// them out of its 3 GB, because the client runs in the same container. So it keeps a 64-bit hash of each. oracle.py marks the full answers.
type Points[Q any] struct {
	Rows     []Point[Q]
	ReadOnly []int32 // the ones the mixed workload may read, because nothing in it changes their answers
}

type Point[Q any] struct {
	Q   Q
	Sum uint64 // 0 when there's nothing to find
}

type Pool struct {
	Orders     Points[int64]
	Customers  Points[string]
	CustOrders Points[int64]
	Categories []PoolRow[[]Category]
	Suggest    []PoolRow[[]Suggestion]
	Reach      []PoolRow[int64]
	Route      []PoolRow[int64] // the answer is the number of steps
	Filtered   []PoolRow[int64]
	Feed       []PoolRow[[]FeedItem]
}

type rawRow struct {
	Q []json.RawMessage `json:"q"`
	A json.RawMessage   `json:"a"`
}

func tuple(b json.RawMessage, into ...any) error {
	var parts []json.RawMessage
	if err := json.Unmarshal(b, &parts); err != nil {
		return err
	}
	if len(parts) != len(into) {
		return fmt.Errorf("expected %d fields, got %d", len(into), len(parts))
	}
	for i, p := range parts {
		if err := json.Unmarshal(p, into[i]); err != nil {
			return err
		}
	}
	return nil
}

func list[T any](b json.RawMessage, one func(json.RawMessage, *T) error) ([]T, error) {
	var parts []json.RawMessage
	if err := json.Unmarshal(b, &parts); err != nil {
		return nil, err
	}
	out := make([]T, len(parts))
	for i, p := range parts {
		if err := one(p, &out[i]); err != nil {
			return nil, err
		}
	}
	return out, nil
}

func readPool[A any](dir, workload string, parse func(json.RawMessage) (A, error)) ([]PoolRow[A], error) {
	f, err := os.Open(filepath.Join(dir, workload+".jsonl"))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var out []PoolRow[A]
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1<<20), 1<<24)
	for sc.Scan() {
		var raw rawRow
		if err := json.Unmarshal(sc.Bytes(), &raw); err != nil {
			return nil, fmt.Errorf("%s line %d: %w", workload, len(out)+1, err)
		}
		var row PoolRow[A]
		nums := []*int64{&row.N1, &row.N2, &row.N3}
		for _, q := range raw.Q {
			if q[0] == '"' {
				err = json.Unmarshal(q, &row.S)
			} else {
				err = json.Unmarshal(q, nums[0])
				nums = nums[1:]
			}
			if err != nil {
				return nil, err
			}
		}
		if string(raw.A) != "null" {
			row.Found = true
			if row.Answer, err = parse(raw.A); err != nil {
				return nil, fmt.Errorf("%s line %d: %w", workload, len(out)+1, err)
			}
		}
		out = append(out, row)
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("%s has no questions", workload)
	}
	return out, nil
}

var hashSeed = maphash.MakeSeed()

// link adds one more value to a hash. The order they're added in matters.
func link[T comparable](sum uint64, v T) uint64 {
	return maphash.Comparable(hashSeed, struct {
		sum uint64
		v   T
	}{sum, v}) | 1 // never 0, which means there's nothing to find
}

func sumOrder(o Order) uint64       { return link(0, o) }
func sumCustomer(c Customer) uint64 { return link(0, c) }
func sumCustomerOrders(c CustomerOrders) uint64 {
	sum := link(0, c.Name)
	for _, o := range c.Orders {
		sum = link(sum, o)
	}
	return sum
}

// checkPoint returns "" when the answer is right, or what's wrong with it.
func checkPoint[Q, A any](want Point[Q], got A, found bool, sum func(A) uint64) string {
	switch {
	case found != (want.Sum != 0):
		return fmt.Sprintf("asked for %v: found is %v, expected %v", want.Q, found, want.Sum != 0)
	case found && sum(got) != want.Sum:
		return fmt.Sprintf("asked for %v: got %+v, which isn't the expected answer", want.Q, got)
	}
	return ""
}

func (p Point[Q]) question(string) []any { return []any{p.Q} }

// readPoints reads a file of questions a piece at a time, on a few cores, and keeps only the hash of each answer.
// readOnly says whether the mixed workload may ask a question.
func readPoints[Q, A any](dir, workload string, parse func(json.RawMessage) (A, error), sum func(A) uint64, readOnly func(Q, A) bool) (p Points[Q], err error) {
	f, err := os.Open(filepath.Join(dir, workload+".jsonl"))
	if err != nil {
		return p, err
	}
	defer f.Close()
	type piece struct {
		lines    []byte
		rows     []Point[Q]
		readOnly []int32
		err      error
	}
	var pieces []*piece
	work := make(chan *piece, 8)
	var wg sync.WaitGroup
	for range 4 {
		wg.Go(func() {
			for b := range work {
				for line := range bytes.Lines(b.lines) {
					var raw struct {
						Q []Q             `json:"q"`
						A json.RawMessage `json:"a"`
					}
					if b.err = json.Unmarshal(line, &raw); b.err != nil {
						break
					}
					row, may := Point[Q]{Q: raw.Q[0]}, true
					if string(raw.A) != "null" {
						var a A
						if a, b.err = parse(raw.A); b.err != nil {
							break
						}
						row.Sum, may = sum(a), readOnly(row.Q, a)
					}
					if may {
						b.readOnly = append(b.readOnly, int32(len(b.rows)))
					}
					b.rows = append(b.rows, row)
				}
				b.lines = nil
			}
		})
	}
	in := bufio.NewReader(f)
	for err == nil {
		b := &piece{lines: make([]byte, 1<<20)}
		var n int
		n, err = io.ReadFull(in, b.lines)
		b.lines = b.lines[:n]
		if err == nil { // finish the last line
			var rest []byte
			rest, err = in.ReadBytes('\n')
			b.lines = append(b.lines, rest...)
		}
		pieces = append(pieces, b)
		work <- b
	}
	close(work)
	wg.Wait()
	if err != io.EOF && err != io.ErrUnexpectedEOF {
		return p, err
	}
	total := 0
	for _, b := range pieces {
		total += len(b.rows)
	}
	p.Rows, p.ReadOnly = make([]Point[Q], 0, total), make([]int32, 0, total)
	for _, b := range pieces {
		if b.err != nil {
			return p, fmt.Errorf("%s: %w", workload, b.err)
		}
		for _, i := range b.readOnly {
			p.ReadOnly = append(p.ReadOnly, i+int32(len(p.Rows)))
		}
		p.Rows = append(p.Rows, b.rows...)
	}
	if total == 0 {
		return p, fmt.Errorf("%s has no questions", workload)
	}
	// Linux keeps the file in memory after it's read, and an embedded database would pay for that too.
	syscall.Syscall6(syscall.SYS_FADVISE64, f.Fd(), 0, 0, 4, 0, 0) // POSIX_FADV_DONTNEED
	return p, nil
}

func parseOrder(b json.RawMessage) (o Order, err error) {
	err = tuple(b, &o.ID, &o.Customer, &o.PlacedAt, &o.Status, &o.Total, &o.Note)
	return
}

func parseCustomer(b json.RawMessage) (c Customer, err error) {
	err = tuple(b, &c.ID, &c.Email, &c.Name, &c.City, &c.Joined, &c.Note)
	return
}

func parseCustomerOrders(b json.RawMessage) (c CustomerOrders, err error) {
	var orders json.RawMessage
	if err = tuple(b, &c.Name, &orders); err != nil {
		return
	}
	c.Orders, err = list(orders, func(b json.RawMessage, o *OrderBrief) error {
		return tuple(b, &o.ID, &o.PlacedAt, &o.Status, &o.Total)
	})
	return
}

func parseNumber(b json.RawMessage) (n int64, err error) { err = json.Unmarshal(b, &n); return }

func loadPool(dir string) (*Pool, error) {
	p := &Pool{}
	var errs [9]error
	done := make(chan struct{})
	jobs := []func(){
		func() {
			p.Orders, errs[0] = readPoints(dir, "order_by_id", parseOrder, sumOrder, func(_ int64, o Order) bool { return o.Customer%writerEvery != 0 })
		},
		func() {
			p.Customers, errs[1] = readPoints(dir, "customer_by_email", parseCustomer, sumCustomer, func(_ string, c Customer) bool { return c.ID%writerEvery != 0 })
		},
		func() {
			p.CustOrders, errs[2] = readPoints(dir, "customer_orders", parseCustomerOrders, sumCustomerOrders, func(id int64, _ CustomerOrders) bool { return id%writerEvery != 0 })
		},
		func() {
			p.Categories, errs[3] = readPool(dir, "products_by_category", func(b json.RawMessage) ([]Category, error) {
				return list(b, func(b json.RawMessage, c *Category) error {
					return tuple(b, &c.Name, &c.Products, &c.Stock, &c.Lowest, &c.Highest)
				})
			})
		},
		func() {
			p.Suggest, errs[4] = readPool(dir, "friends_of_friends", func(b json.RawMessage) ([]Suggestion, error) {
				return list(b, func(b json.RawMessage, s *Suggestion) error { return tuple(b, &s.Person, &s.Shared) })
			})
		},
		func() { p.Reach, errs[5] = readPool(dir, "reachable_3", parseNumber) },
		func() { p.Route, errs[6] = readPool(dir, "shortest_route", parseNumber) },
		func() { p.Filtered, errs[7] = readPool(dir, "filtered_route", parseNumber) },
		func() {
			p.Feed, errs[8] = readPool(dir, "friend_feed", func(b json.RawMessage) ([]FeedItem, error) {
				return list(b, func(b json.RawMessage, f *FeedItem) error {
					return tuple(b, &f.Post, &f.CreatedAt, &f.Author, &f.AuthorName, &f.Text, &f.Likes)
				})
			})
		},
	}
	for _, j := range jobs {
		go func() { j(); done <- struct{}{} }()
	}
	for range jobs {
		<-done
	}
	for _, err := range errs {
		if err != nil {
			return nil, err
		}
	}
	return p, nil
}

// Each check returns "" when the answer is right, or what's wrong with it.

func checkRow[A comparable](want PoolRow[A], got A, found bool) string {
	if want.Found != found {
		return fmt.Sprintf("found is %v, expected %v", found, want.Found)
	}
	if found && got != want.Answer {
		return fmt.Sprintf("got %+v, expected %+v", got, want.Answer)
	}
	return ""
}

func checkList[T comparable](want PoolRow[[]T], got []T) string {
	if !slices.Equal(got, want.Answer) {
		return fmt.Sprintf("got %+v, expected %+v", got, want.Answer)
	}
	return ""
}

// checkRoute checks the length and both ends. oracle.py checks every step, outside the timed runs.
func checkRoute(want PoolRow[int64], route []int64) string {
	if !want.Found {
		if route != nil {
			return fmt.Sprintf("got route %v, expected none", route)
		}
		return ""
	}
	if int64(len(route)) != want.Answer+1 || route[0] != want.N1 || route[len(route)-1] != want.N2 {
		return fmt.Sprintf("got route %v from %d to %d, expected %d steps", route, want.N1, want.N2, want.Answer)
	}
	return ""
}
