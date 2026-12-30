package main

// Mistakes made on purpose, to prove that the checks notice them.

import (
	"context"
	"fmt"
	"math"
	"sync/atomic"
	"time"
)

func plantMistake(d DB, name string) (DB, error) {
	switch name {
	case "wrong-answer", "lost-write", "half-order", "busy-client", "oversell", "slow-start":
		return &plantedDB{DB: d, name: name, start: time.Now()}, nil
	}
	return nil, fmt.Errorf("unknown mistake %q", name)
}

type plantedDB struct {
	DB
	name  string
	n     atomic.Int64
	start time.Time
}

func (p *plantedDB) Client(ctx context.Context) (Client, error) {
	c, err := p.DB.Client(ctx)
	return &plantedClient{c, p}, err
}

type plantedClient struct {
	Client
	p *plantedDB
}

// now is true once every so many calls, for the mistake it's asked about.
func (c *plantedClient) now(name string, every int64) bool {
	return c.p.name == name && c.p.n.Add(1)%every == 0
}

func (c *plantedClient) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	if c.p.name == "slow-start" { // halves its delay every three seconds, as a server that's still warming up might
		time.Sleep(time.Duration(20e6 * math.Exp2(-time.Since(c.p.start).Seconds()/3)))
	}
	o, ok, err := c.Client.OrderByID(ctx, id)
	if c.now("wrong-answer", 90) {
		o.Total++
	}
	return o, ok, err
}

func (c *plantedClient) ShortestRoute(ctx context.Context, a, b int64) ([]int64, error) {
	r, err := c.Client.ShortestRoute(ctx, a, b)
	if len(r) > 2 && c.now("wrong-answer", 90) {
		r[1] = r[len(r)-1] // the right length and the right ends, through a step that isn't there
	}
	return r, err
}

func (c *plantedClient) InsertOrder(ctx context.Context, o Order) error {
	if c.now("lost-write", 200) {
		return nil // says it's saved, and never sends it
	}
	return c.Client.InsertOrder(ctx, o)
}

func (c *plantedClient) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	if c.p.name == "half-order" {
		t, ok, err := c.Client.PlaceOrder(ctx, o, items)
		if ok && c.now("half-order", 200) {
			// Loses the lines and keeps the order, with the right total. Only the counts can notice.
			if _, err := c.Client.DeleteOrder(ctx, o.ID); err != nil {
				return t, ok, err
			}
			o.Total = t
			return t, ok, c.Client.InsertOrder(ctx, o)
		}
		return t, ok, err
	}
	if c.p.name == "oversell" {
		for i := range items {
			if items[i].Quantity > maxStock {
				smaller := append([]Item(nil), items...)
				smaller[i].Quantity = 1
				return c.Client.PlaceOrder(ctx, o, smaller) // accepts an order it should refuse
			}
		}
	}
	return c.Client.PlaceOrder(ctx, o, items)
}
