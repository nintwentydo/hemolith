package main

// httpstub is a small HTTP server that answers from memory in JSON. It isn't a database.
// It shows the most that HTTP and JSON would let Hemolith do on these cores.
// Each request is decoded and each answer is encoded for real, as a server would have to.

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"time"
)

var stubAddress = "127.0.0.1:" + port(28080)

func init() {
	register(Spec{
		Name: "httpstub", Label: "HTTP and JSON only (not a database)", Image: "self", NeedsPool: true,
		Env:        map[string]string{"PORT_SHIFT": os.Getenv("PORT_SHIFT")},
		Entrypoint: "/driver", Args: []string{"stub", "-pool", "/pool"},
		Isolation: "none", Notes: []string{"Answers come from the server's memory. Nothing is saved."},
	}, func(context.Context, Config) (DB, error) { return stubDB{}, nil })
}

type stubRequest struct {
	Ask   string  `json:"ask"`
	IDs   []int64 `json:"ids,omitempty"`
	Text  string  `json:"text,omitempty"`
	Order *Order  `json:"order,omitempty"`
	Items []Item  `json:"items,omitempty"`
}

type stubAnswer[T any] struct {
	Found bool `json:"found"`
	Value T    `json:"value"`
}

func serveStub(pool string) error {
	b, err := newAnswerBook(pool)
	if err != nil {
		return err
	}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /ask", func(w http.ResponseWriter, r *http.Request) {
		var q stubRequest
		if err := json.NewDecoder(r.Body).Decode(&q); err != nil {
			http.Error(w, err.Error(), http.StatusBadRequest)
			return
		}
		body, err := json.Marshal(b.answer(q))
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		w.Write(body)
	})
	fmt.Println("listening on", stubAddress)
	return http.ListenAndServe(stubAddress, mux)
}

func (b *answerBook) answer(q stubRequest) any {
	id := func(i int) int64 {
		if i < len(q.IDs) {
			return q.IDs[i]
		}
		return 0
	}
	switch q.Ask {
	case "order_by_id":
		v, ok := b.orders[id(0)]
		return stubAnswer[Order]{ok, v}
	case "customer_by_email":
		v, ok := b.customers[q.Text]
		return stubAnswer[Customer]{ok, v}
	case "customer_orders":
		v, ok := b.custOrders[id(0)]
		return stubAnswer[CustomerOrders]{ok, v}
	case "products_by_category":
		return stubAnswer[[]Category]{true, b.categories}
	case "friends_of_friends":
		return stubAnswer[[]Suggestion]{true, b.suggest[id(0)]}
	case "reachable_3":
		return stubAnswer[int64]{true, b.reach[id(0)]}
	case "route":
		v := b.routeFor(id(0), id(1), id(2))
		return stubAnswer[[]int64]{v != nil, v}
	case "friend_feed":
		return stubAnswer[[]FeedItem]{true, b.feed[id(0)]}
	case "place_order":
		t, ok := b.place(q.Items)
		return stubAnswer[int64]{ok, t}
	}
	return stubAnswer[bool]{true, true} // the other writes
}

type stubDB struct{}

func (stubDB) Client(context.Context) (Client, error) {
	t := &http.Transport{MaxIdleConnsPerHost: 1, DisableCompression: true,
		DialContext: (&net.Dialer{Timeout: 5 * time.Second}).DialContext}
	return &stubClient{http: &http.Client{Transport: t}}, nil
}
func (stubDB) Load(context.Context, string) error                { return nil }
func (stubDB) Totals(context.Context) (map[string]int64, error)  { return nil, nil }
func (stubDB) Changes(context.Context) (map[string]int64, error) { return nil, nil }
func (stubDB) Rows(context.Context, func(_, _ int64), func(_, _, _, _, _ int64)) error {
	return nil
}
func (stubDB) Retries() int64 { return 0 }
func (stubDB) Close() error   { return nil }
func (d stubDB) Settings(ctx context.Context) (map[string]string, error) {
	c, _ := d.Client(ctx)
	_, err := c.UpdateOrder(ctx, 1, "new")
	return map[string]string{"saves writes": "no"}, err
}

type stubClient struct{ http *http.Client }

func stubAsk[T any](ctx context.Context, c *stubClient, q stubRequest) (v T, found bool, err error) {
	body, err := json.Marshal(q)
	if err != nil {
		return
	}
	req, err := http.NewRequestWithContext(ctx, "POST", "http://"+stubAddress+"/ask", bytes.NewReader(body))
	if err != nil {
		return
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return
	}
	if resp.StatusCode != http.StatusOK {
		return v, false, fmt.Errorf("status %d: %s", resp.StatusCode, raw)
	}
	var a stubAnswer[T]
	err = json.Unmarshal(raw, &a)
	return a.Value, a.Found, err
}

func (c *stubClient) Close() error { c.http.CloseIdleConnections(); return nil }

func (c *stubClient) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	return stubAsk[Order](ctx, c, stubRequest{Ask: "order_by_id", IDs: []int64{id}})
}
func (c *stubClient) CustomerByEmail(ctx context.Context, email string) (Customer, bool, error) {
	return stubAsk[Customer](ctx, c, stubRequest{Ask: "customer_by_email", Text: email})
}
func (c *stubClient) CustomerOrders(ctx context.Context, id int64) (CustomerOrders, bool, error) {
	return stubAsk[CustomerOrders](ctx, c, stubRequest{Ask: "customer_orders", IDs: []int64{id}})
}
func (c *stubClient) ProductsByCategory(ctx context.Context) ([]Category, error) {
	v, _, err := stubAsk[[]Category](ctx, c, stubRequest{Ask: "products_by_category"})
	return v, err
}
func (c *stubClient) InsertOrder(ctx context.Context, o Order) error {
	_, _, err := stubAsk[bool](ctx, c, stubRequest{Ask: "insert_order", Order: &o})
	return err
}
func (c *stubClient) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	return stubAsk[int64](ctx, c, stubRequest{Ask: "place_order", Order: &o, Items: items})
}
func (c *stubClient) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	v, _, err := stubAsk[bool](ctx, c, stubRequest{Ask: "update_order", IDs: []int64{id}, Text: status})
	return v, err
}
func (c *stubClient) DeleteOrder(ctx context.Context, id int64) (bool, error) {
	v, _, err := stubAsk[bool](ctx, c, stubRequest{Ask: "delete_order", IDs: []int64{id}})
	return v, err
}
func (c *stubClient) FriendsOfFriends(ctx context.Context, id int64) ([]Suggestion, error) {
	v, _, err := stubAsk[[]Suggestion](ctx, c, stubRequest{Ask: "friends_of_friends", IDs: []int64{id}})
	return v, err
}
func (c *stubClient) Reachable3(ctx context.Context, id int64) (int64, error) {
	v, _, err := stubAsk[int64](ctx, c, stubRequest{Ask: "reachable_3", IDs: []int64{id}})
	return v, err
}
func (c *stubClient) ShortestRoute(ctx context.Context, a, b int64) ([]int64, error) {
	return c.FilteredRoute(ctx, a, b, 0)
}
func (c *stubClient) FilteredRoute(ctx context.Context, a, b, since int64) ([]int64, error) {
	v, _, err := stubAsk[[]int64](ctx, c, stubRequest{Ask: "route", IDs: []int64{a, b, since}})
	return v, err
}
func (c *stubClient) FriendFeed(ctx context.Context, id int64) ([]FeedItem, error) {
	v, _, err := stubAsk[[]FeedItem](ctx, c, stubRequest{Ask: "friend_feed", IDs: []int64{id}})
	return v, err
}
