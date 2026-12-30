package main

// A place for Hemolith, which can't be measured yet. Every method says "not built yet", and nothing registers it, so `all` leaves it out.
//
// To fill it in, once Hemolith has a server and its HTTP format is settled:
//   - Add an init function that calls register with a Spec: the container to run, how to prepare its folder, where its logs are, and which
//     arguments turn saving off, so that the safety check can prove it notices. postgres.go is a full example, and httpstub.go is a small one.
//   - Give hemolithDB whatever it needs to connect, and give each hemolithClient a connection of its own.
//   - Turn our whole-number IDs into UUIDv7 on the way in, and back again on the way out. The same number must always give the same UUID,
//     and a higher number must give a higher UUID, because the rules for ties go by ID.
//   - Return errUnknown for a write that may have been saved, and errNoCustomer for an order from a customer that doesn't exist.
//   - Then run `all --size tiny --db hemolith --no-lock`. It checks every answer and plants every mistake.

import (
	"context"
	"errors"
)

var errNotBuilt = errors.New("hemolith: not built yet")

type hemolithDB struct{}

type hemolithClient struct{}

// These two lines stop the build if the contract in adapter.go changes and this file doesn't.
var (
	_ DB     = hemolithDB{}
	_ Client = hemolithClient{}
)

func (hemolithDB) Client(context.Context) (Client, error)           { return nil, errNotBuilt }
func (hemolithDB) Load(context.Context, string) error               { return errNotBuilt }
func (hemolithDB) Totals(context.Context) (map[string]int64, error) { return nil, errNotBuilt }
func (hemolithDB) Changes(context.Context) (map[string]int64, error) {
	return nil, errNotBuilt
}
func (hemolithDB) Settings(context.Context) (map[string]string, error) { return nil, errNotBuilt }
func (hemolithDB) Retries() int64                                      { return 0 }
func (hemolithDB) Close() error                                        { return errNotBuilt }

func (hemolithClient) OrderByID(context.Context, int64) (Order, bool, error) {
	return Order{}, false, errNotBuilt
}
func (hemolithClient) CustomerByEmail(context.Context, string) (Customer, bool, error) {
	return Customer{}, false, errNotBuilt
}
func (hemolithClient) CustomerOrders(context.Context, int64) (CustomerOrders, bool, error) {
	return CustomerOrders{}, false, errNotBuilt
}
func (hemolithClient) ProductsByCategory(context.Context) ([]Category, error) {
	return nil, errNotBuilt
}

func (hemolithClient) InsertOrder(context.Context, Order) error { return errNotBuilt }
func (hemolithClient) PlaceOrder(context.Context, Order, []Item) (int64, bool, error) {
	return 0, false, errNotBuilt
}
func (hemolithClient) UpdateOrder(context.Context, int64, string) (bool, error) {
	return false, errNotBuilt
}
func (hemolithClient) DeleteOrder(context.Context, int64) (bool, error) { return false, errNotBuilt }

func (hemolithClient) FriendsOfFriends(context.Context, int64) ([]Suggestion, error) {
	return nil, errNotBuilt
}
func (hemolithClient) Reachable3(context.Context, int64) (int64, error) { return 0, errNotBuilt }
func (hemolithClient) ShortestRoute(context.Context, int64, int64) ([]int64, error) {
	return nil, errNotBuilt
}
func (hemolithClient) FilteredRoute(context.Context, int64, int64, int64) ([]int64, error) {
	return nil, errNotBuilt
}
func (hemolithClient) FriendFeed(context.Context, int64) ([]FeedItem, error) {
	return nil, errNotBuilt
}

func (hemolithClient) Close() error { return errNotBuilt }
