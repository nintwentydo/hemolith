package main

// Whenever nobody is timing, every answer that the client by hand gets is read a second time, by the client in hemolith.go, from the very same bytes. The two
// share no code for reading a value. If they don't agree, or didn't ask for the same thing, that's a wrong answer.

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"reflect"
)

type twice struct {
	hand      *byHand
	library   *hemolithClient
	sent, got bytes.Buffer // what went over the wire for the last request, and what came back
	asked     error        // how the two requests differ
}

func newTwice(d *hemolithDB) *twice {
	t := &twice{hand: newByHand(d)}
	dial := t.hand.dial
	t.hand.dial = func(ctx context.Context) (net.Conn, error) {
		c, err := dial(ctx)
		if err != nil {
			return nil, err
		}
		return overheard{c, t}, nil
	}
	t.library = &hemolithClient{db: d, http: &http.Client{Transport: t}}
	return t
}

// overheard is a connection that keeps a copy of everything.
type overheard struct {
	net.Conn
	t *twice
}

func (o overheard) Write(b []byte) (int, error) {
	n, err := o.Conn.Write(b)
	o.t.sent.Write(b[:n])
	return n, err
}

func (o overheard) Read(b []byte) (int, error) {
	n, err := o.Conn.Read(b)
	o.t.got.Write(b[:n])
	return n, err
}

// RoundTrip is what the other client has in place of a network. It gets the answer that has come already.
func (t *twice) RoundTrip(r *http.Request) (*http.Response, error) {
	first, err := http.ReadRequest(bufio.NewReader(&t.sent))
	if err != nil {
		t.asked = err
		return nil, err
	}
	t.asked = sameRequest(first, r)
	a, err := http.ReadResponse(bufio.NewReader(&t.got), r)
	if err == nil && a.Header.Get(requestName) == first.Header.Get(requestName) { // each has its own name for it
		a.Header.Set(requestName, r.Header.Get(requestName))
	}
	return a, err
}

func sameRequest(a, b *http.Request) error {
	if a.Method != b.Method || a.URL.Path != b.URL.Path || a.Host != b.URL.Host {
		return fmt.Errorf("%s %s%s and %s %s%s", a.Method, a.Host, a.URL.Path, b.Method, b.URL.Host, b.URL.Path)
	}
	if a.Header.Get(requestName) == "" || b.Header.Get(requestName) == "" {
		return errors.New("a request without a name")
	}
	for _, name := range []string{"Authorization", "Content-Type"} { // not in words, because one of them is the password
		if x := a.Header.Get(name); x == "" || x != b.Header.Get(name) {
			return errors.New("different headers called " + name)
		}
	}
	x, err1 := decoded(a.Body)
	y, err2 := decoded(b.Body)
	if err := errors.Join(err1, err2); err != nil {
		return err
	}
	if !reflect.DeepEqual(x, y) {
		return fmt.Errorf("%v and %v", x, y)
	}
	return nil
}

func decoded(from io.Reader) (v any, err error) {
	raw, err := io.ReadAll(from)
	if err != nil {
		return nil, err
	}
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	if err = d.Decode(&v); err == nil && d.InputOffset() != int64(len(raw)) {
		err = errors.New("there's more after the request")
	}
	return v, err
}

// ask puts one question with the first client, and has the second one read the answer.
func (t *twice) ask(ask func(Client) ([]any, error)) ([]any, error) {
	t.sent.Reset()
	t.got.Reset()
	t.asked = errors.New("the other client sent nothing")
	mine, err := ask(t.hand)
	if t.sent.Len() == 0 { // it never got that far
		return mine, err
	}
	theirs, theirErr := ask(t.library)
	switch {
	case errors.Is(err, errBadAnswer): // the client by hand is the stricter one, and it says why
		return mine, err
	case errors.Is(err, errUnknown) && errors.Is(theirErr, errUnknown): // perhaps not even the request got there whole
		return mine, err
	case t.asked != nil:
		err = notExpected("the two clients asked for different things: %v", t.asked)
	case kindOf(err) != kindOf(theirErr):
		err = notExpected("the client by hand says %v, and the other one says %v", err, theirErr)
	case err == nil && !reflect.DeepEqual(mine, theirs):
		err = notExpected("the client by hand read %+v, and the other one read %+v", mine, theirs)
	default:
		return mine, err
	}
	for i, v := range mine { // nobody may use what they don't agree about
		mine[i] = reflect.Zero(reflect.TypeOf(v)).Interface()
	}
	return mine, err
}

// kindOf sorts errors by what a caller can do about them.
func kindOf(err error) string {
	var e *hemolithError
	switch {
	case err == nil:
		return ""
	case errors.Is(err, errUnknown):
		return "unknown"
	case errors.Is(err, errNoCustomer):
		return "no such customer"
	case errors.As(err, &e):
		return e.Code
	}
	return err.Error()
}

func (t *twice) Close() error { return errors.Join(t.hand.Close(), t.library.Close()) }

func (t *twice) loseLines(ctx context.Context, order int64) error {
	return t.hand.loseLines(ctx, order)
}

func (t *twice) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { o, ok, err := c.OrderByID(ctx, id); return []any{o, ok}, err })
	return a[0].(Order), a[1].(bool), err
}

func (t *twice) CustomerByEmail(ctx context.Context, email string) (Customer, bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { u, ok, err := c.CustomerByEmail(ctx, email); return []any{u, ok}, err })
	return a[0].(Customer), a[1].(bool), err
}

func (t *twice) CustomerOrders(ctx context.Context, id int64) (CustomerOrders, bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { o, ok, err := c.CustomerOrders(ctx, id); return []any{o, ok}, err })
	return a[0].(CustomerOrders), a[1].(bool), err
}

func (t *twice) ProductsByCategory(ctx context.Context) ([]Category, error) {
	a, err := t.ask(func(c Client) ([]any, error) { g, err := c.ProductsByCategory(ctx); return []any{g}, err })
	return a[0].([]Category), err
}

func (t *twice) InsertOrder(ctx context.Context, o Order) error {
	_, err := t.ask(func(c Client) ([]any, error) { return nil, c.InsertOrder(ctx, o) })
	return err
}

func (t *twice) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { n, ok, err := c.PlaceOrder(ctx, o, items); return []any{n, ok}, err })
	return a[0].(int64), a[1].(bool), err
}

func (t *twice) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { ok, err := c.UpdateOrder(ctx, id, status); return []any{ok}, err })
	return a[0].(bool), err
}

func (t *twice) DeleteOrder(ctx context.Context, id int64) (bool, error) {
	a, err := t.ask(func(c Client) ([]any, error) { ok, err := c.DeleteOrder(ctx, id); return []any{ok}, err })
	return a[0].(bool), err
}

func (t *twice) FriendsOfFriends(ctx context.Context, person int64) ([]Suggestion, error) {
	a, err := t.ask(func(c Client) ([]any, error) { s, err := c.FriendsOfFriends(ctx, person); return []any{s}, err })
	return a[0].([]Suggestion), err
}

func (t *twice) Reachable3(ctx context.Context, person int64) (int64, error) {
	a, err := t.ask(func(c Client) ([]any, error) { n, err := c.Reachable3(ctx, person); return []any{n}, err })
	return a[0].(int64), err
}

func (t *twice) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	a, err := t.ask(func(c Client) ([]any, error) { r, err := c.ShortestRoute(ctx, from, to); return []any{r}, err })
	return a[0].([]int64), err
}

func (t *twice) FilteredRoute(ctx context.Context, from, to, since int64) ([]int64, error) {
	return t.hand.FilteredRoute(ctx, from, to, since)
}

func (t *twice) FriendFeed(ctx context.Context, person int64) ([]FeedItem, error) {
	a, err := t.ask(func(c Client) ([]any, error) { f, err := c.FriendFeed(ctx, person); return []any{f}, err })
	return a[0].([]FeedItem), err
}
