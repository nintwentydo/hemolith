package main

// The expected answers, as written by oracle.py. One JSON object per line: {"q": [...], "a": ...}.

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
)

type PoolRow[A any] struct {
	N1, N2, N3 int64  // number arguments, in order
	S          string // the text argument
	Found      bool
	Answer     A
}

type Pool struct {
	Orders     []PoolRow[Order]
	Customers  []PoolRow[Customer]
	CustOrders []PoolRow[CustomerOrders]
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

func parseNumber(b json.RawMessage) (n int64, err error) { err = json.Unmarshal(b, &n); return }

func loadPool(dir string) (*Pool, error) {
	p := &Pool{}
	var errs [9]error
	done := make(chan struct{})
	jobs := []func(){
		func() {
			p.Orders, errs[0] = readPool(dir, "order_by_id", func(b json.RawMessage) (o Order, err error) {
				err = tuple(b, &o.ID, &o.Customer, &o.PlacedAt, &o.Status, &o.Total, &o.Note)
				return
			})
		},
		func() {
			p.Customers, errs[1] = readPool(dir, "customer_by_email", func(b json.RawMessage) (c Customer, err error) {
				err = tuple(b, &c.ID, &c.Email, &c.Name, &c.City, &c.Joined, &c.Note)
				return
			})
		},
		func() {
			p.CustOrders, errs[2] = readPool(dir, "customer_orders", func(b json.RawMessage) (c CustomerOrders, err error) {
				var orders json.RawMessage
				if err = tuple(b, &c.Name, &orders); err != nil {
					return
				}
				c.Orders, err = list(orders, func(b json.RawMessage, o *OrderBrief) error {
					return tuple(b, &o.ID, &o.PlacedAt, &o.Status, &o.Total)
				})
				return
			})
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

func checkCustomerOrders(want PoolRow[CustomerOrders], got CustomerOrders, found bool) string {
	if want.Found != found || got.Name != want.Answer.Name || !slices.Equal(got.Orders, want.Answer.Orders) {
		return fmt.Sprintf("got %v %+v, expected %v %+v", found, got, want.Found, want.Answer)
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
