package main

// What the client by hand takes for an answer. The answers here come from memory, not from a server, so nothing in this file uses the network.

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"iter"
	"math/rand/v2"
	"net"
	"net/http"
	"reflect"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"
)

// canned is a connection to a server that knows beforehand what it'll say. Each request gets the next of its answers, a few bytes at a time.
type canned struct {
	net.Conn
	answers     []string
	piece       int
	asked, left bytes.Buffer
}

func (c *canned) Write(b []byte) (int, error) {
	if len(c.answers) > 0 {
		c.left.WriteString(c.answers[0])
		c.answers = c.answers[1:]
	}
	return c.asked.Write(b)
}
func (c *canned) Read(b []byte) (int, error)  { return c.left.Read(b[:min(len(b), c.piece)]) } // after the last byte, the connection has ended
func (c *canned) SetDeadline(time.Time) error { return nil }
func (c *canned) Close() error                { return nil }

// answered makes the client get these answers, and counts its connections. Each one starts with the answer after the last one that was given.
func answered(c *byHand, piece int, answers ...string) (connections *int) {
	connections = new(int)
	var last *canned
	c.dial = func(context.Context) (net.Conn, error) {
		if *connections++; last != nil {
			answers = last.answers
		}
		last = &canned{answers: answers, piece: piece}
		return last, nil
	}
	return connections
}

func handFor(t *testing.T) *byHand {
	d, err := openHemolith(t.Context(), Config{Settings: "../settings"})
	if err != nil {
		t.Fatal(err)
	}
	return newByHand(d.(*hemolithDB))
}

// twiceFor has the other client read the same answers too.
func twiceFor(t *testing.T, piece int, answers ...string) *twice {
	both := newTwice(handFor(t).db)
	answered(both.hand, piece, answers...)
	dial := both.hand.dial
	both.hand.dial = func(ctx context.Context) (net.Conn, error) {
		c, err := dial(ctx)
		return overheard{c, both}, err
	}
	return both
}

const headers = "HTTP/1.1 200 OK\r\nDate: Thu, 31 Dec 2026 12:00:00 GMT\r\nContent-Type: application/json\r\nCache-Control: no-store\r\n"

func inOne(body string) string {
	return fmt.Sprintf("%sContent-Length: %d\r\n\r\n%s", headers, len(body), body)
}

func inPieces(body string, size int) string {
	out := headers + "Transfer-Encoding: chunked\r\n\r\n"
	for part := range slices.Chunk([]byte(body), size) {
		out += fmt.Sprintf("%x\r\n%s\r\n", len(part), part)
	}
	return out + "0\r\n\r\n"
}

// ------------------------------------------------------------ what the server writes

type uid int64 // one of our numbers that goes over the wire as an ID

func inJSON(v any) string {
	switch v := v.(type) {
	case uid:
		return `"` + hemolithID(int64(v)) + `"`
	case []any:
		var parts []string
		for _, x := range v {
			parts = append(parts, inJSON(x))
		}
		return "[" + strings.Join(parts, ",") + "]"
	}
	var b strings.Builder
	e := json.NewEncoder(&b)
	e.SetEscapeHTML(false)
	e.Encode(v)
	return strings.TrimSpace(b.String())
}

func table(columns string, changed int, rows ...any) string {
	return fmt.Sprintf(`{"columns":[%s],"rows":%s,"changed":%d,"complete":true}`, columns, inJSON(append([]any{}, rows...)), changed)
}

func ofOne(there any, columns string, row ...any) string {
	if !there.(bool) {
		return table(columns, 0)
	}
	return table(columns, 0, row)
}

func numberOf(yes any) int {
	if yes.(bool) {
		return 1
	}
	return 0
}

// known is one question, some right answers to it, and how the server writes an answer with those values. The columns are as a real server sent them.
type known struct {
	workload string
	ask      func(Client) ([]any, error)
	right    [][]any
	body     func(v []any) string
}

var newOne = Order{ID: 2_000_000_001, Customer: 72, PlacedAt: 1_710_028_800_000, Status: "new", Total: 88_114, Note: "môi trường"}

func placing(items ...Item) known {
	return known{"place_order",
		func(c Client) ([]any, error) {
			n, ok, err := c.PlaceOrder(context.Background(), newOne, items)
			return []any{n, ok}, err
		},
		[][]any{{int64(88_114), true}},
		func(v []any) string { return table(`{"name":"total","type":"int"}`, 2*len(items)+1, []any{v[0]}) }}
}

var everyAnswer = []known{
	{"order_by_id",
		func(c Client) ([]any, error) {
			o, ok, err := c.OrderByID(context.Background(), 7)
			return []any{o, ok}, err
		},
		[][]any{{Order{7, 72, 1_710_028_800_000, "sent", 276_696, "Chloé, Nguyễn <&> 山"}, true}, {Order{7, 0, 0, "", -5, ""}, true}, {Order{ID: 7}, false}},
		func(v []any) string {
			o := v[0].(Order)
			return ofOne(v[1], `{"name":"customer","type":"id"},{"name":"placed_at","type":"int"},{"name":"status","type":"text"},{"name":"total","type":"int"},{"name":"note","type":"text"}`,
				uid(o.Customer), o.PlacedAt, o.Status, o.Total, o.Note)
		}},
	{"customer_by_email",
		func(c Client) ([]any, error) {
			u, ok, err := c.CustomerByEmail(context.Background(), "chloé@example.com")
			return []any{u, ok}, err
		},
		[][]any{{Customer{72, "chloé@example.com", "Quinn Jones", "Zürich", 1_706_261_831_395, "yellow w"}, true}, {Customer{Email: "chloé@example.com"}, false}},
		func(v []any) string {
			u := v[0].(Customer)
			return ofOne(v[1], `{"name":"id","type":"id"},{"name":"name","type":"text"},{"name":"city","type":"text"},{"name":"joined","type":"int"},{"name":"note","type":"text"}`,
				uid(u.ID), u.Name, u.City, u.Joined, u.Note)
		}},
	{"customer_orders",
		func(c Client) ([]any, error) {
			o, ok, err := c.CustomerOrders(context.Background(), 7)
			return []any{o, ok}, err
		},
		[][]any{{CustomerOrders{"Finn Fraser", []OrderBrief{{3180, 1_733_356_800_000, "sent", 213_018}, {4404, 1_686_700_800_000, "packed", 5}}}, true},
			{CustomerOrders{Name: "Nguyễn"}, true}, {CustomerOrders{}, false}},
		func(v []any) string {
			newest := []any{}
			for _, o := range v[0].(CustomerOrders).Orders {
				newest = append(newest, []any{uid(o.ID), o.PlacedAt, o.Status, o.Total})
			}
			return ofOne(v[1], `{"name":"name","type":"text"},{"name":"newest","type":"list(id, int, text, int)"}`, v[0].(CustomerOrders).Name, newest)
		}},
	{"products_by_category",
		func(c Client) ([]any, error) {
			g, err := c.ProductsByCategory(context.Background())
			return []any{g}, err
		},
		[][]any{{[]Category{{"category-00", 2, 1_390_200, 18_438, 49_537}, {"category-01", 1, 0, 30_846, 30_846}}}, {[]Category{}}},
		func(v []any) string {
			var rows []any
			for _, g := range v[0].([]Category) {
				rows = append(rows, []any{g.Name, g.Products, g.Stock, g.Lowest, g.Highest})
			}
			return table(`{"name":"category","type":"text"},{"name":"products","type":"int"},{"name":"stock","type":"int"},{"name":"lowest","type":"int"},{"name":"highest","type":"int"}`, 0, rows...)
		}},
	{"friends_of_friends",
		func(c Client) ([]any, error) {
			s, err := c.FriendsOfFriends(context.Background(), 35)
			return []any{s}, err
		},
		[][]any{{[]Suggestion{{145, 4}, {229, 4}, {41, 3}}}, {[]Suggestion(nil)}},
		func(v []any) string {
			var rows []any
			for _, s := range v[0].([]Suggestion) {
				rows = append(rows, []any{uid(s.Person), s.Shared})
			}
			return table(`{"name":"person","type":"id"},{"name":"shared","type":"int"}`, 0, rows...)
		}},
	{"reachable_3",
		func(c Client) ([]any, error) { n, err := c.Reachable3(context.Background(), 266); return []any{n}, err },
		[][]any{{int64(318)}, {int64(0)}},
		func(v []any) string { return table(`{"name":"people","type":"int"}`, 0, []any{v[0]}) }},
	{"shortest_route",
		func(c Client) ([]any, error) {
			r, err := c.ShortestRoute(context.Background(), 270, 343)
			return []any{r}, err
		},
		[][]any{{[]int64{270, 116, 310, 343}}, {[]int64{270}}, {[]int64(nil)}},
		func(v []any) string {
			route := []any{}
			for _, n := range v[0].([]int64) {
				route = append(route, uid(n))
			}
			return ofOne(len(route) > 0, `{"name":"route","type":"list(id)"}`, route)
		}},
	{"friend_feed",
		func(c Client) ([]any, error) { f, err := c.FriendFeed(context.Background(), 51); return []any{f}, err },
		[][]any{{[]FeedItem{{707, 1_758_067_200_000, 265, "Jack Young", "garden evening", 2}, {442, 1_758_067_200_000, 110, "Chloé Itō", "", 0}}}, {[]FeedItem(nil)}},
		func(v []any) string {
			var rows []any
			for _, f := range v[0].([]FeedItem) {
				rows = append(rows, []any{uid(f.Post), f.CreatedAt, uid(f.Author), f.AuthorName, f.Text, f.Likes})
			}
			return table(`{"name":"id","type":"id"},{"name":"created_at","type":"int"},{"name":"author","type":"id"},{"name":"name","type":"text"},{"name":"text","type":"text"},{"name":"likes","type":"int"}`, 0, rows...)
		}},
	{"insert_order",
		func(c Client) ([]any, error) { return nil, c.InsertOrder(context.Background(), newOne) },
		[][]any{nil},
		func([]any) string { return `{"changed":1,"complete":true}` }},
	placing(Item{1, 2}),
	placing(Item{1, 2}, Item{5, 1}, Item{6, 1}, Item{9, 3}, Item{12, 1}),
	{"update_order",
		func(c Client) ([]any, error) {
			ok, err := c.UpdateOrder(context.Background(), 7, "sent")
			return []any{ok}, err
		},
		[][]any{{true}, {false}},
		func(v []any) string { return fmt.Sprintf(`{"changed":%d,"complete":true}`, numberOf(v[0])) }},
	{"delete_order",
		func(c Client) ([]any, error) {
			ok, err := c.DeleteOrder(context.Background(), 7)
			return []any{ok}, err
		},
		[][]any{{true}, {false}},
		func(v []any) string { return fmt.Sprintf(`{"changed":%d,"complete":true}`, numberOf(v[0])) }},
}

// ------------------------------------------------------------ what it takes

func TestBothClientsReadEveryAnswer(t *testing.T) {
	left := slices.DeleteFunc(slices.Clone(workloadNames), func(w string) bool { return w == "filtered_route" || w == "mixed" }) // it can't, and it's the others together
	for _, k := range everyAnswer {
		left = slices.DeleteFunc(left, func(w string) bool { return w == k.workload })
		for _, right := range k.right {
			body := k.body(right)
			for _, answer := range []string{inOne(body), inPieces(body, 1), inPieces(body, 50), inPieces(body, 1<<20)} {
				for _, piece := range []int{1, 7, 1 << 20} {
					hand := handFor(t)
					connections := answered(hand, piece, answer, answer)
					both := twiceFor(t, piece, answer, answer)
					for range 2 { // the second one on the same connection
						if got, err := k.ask(hand); err != nil || !reflect.DeepEqual(got, right) {
							t.Fatalf("%s: got %+v, %v from %s", k.workload, got, err, answer)
						}
						if got, err := k.ask(both); err != nil || !reflect.DeepEqual(got, right) {
							t.Fatalf("%s: both got %+v, %v from %s", k.workload, got, err, answer)
						}
					}
					if *connections != 1 {
						t.Fatalf("%s: %d connections for two requests", k.workload, *connections)
					}
				}
			}
		}
	}
	if len(left) > 0 {
		t.Errorf("nobody tried %v", left)
	}
}

// What has come waits in a buffer of 64 KB. Here answers are longer than that, or so many that they reach its end again and again.
func TestLongAnswersAndManyOnOneConnection(t *testing.T) {
	groups := func(n int) (out []Category) {
		for i := range n {
			out = append(out, Category{fmt.Sprintf("category %d ő", i), int64(i), int64(i) * 1_000_003, 7, int64(n)})
		}
		return out
	}
	k := everyAnswer[slices.IndexFunc(everyAnswer, func(k known) bool { return k.workload == "products_by_category" })]
	for _, piece := range []int{999, 65_536, 1 << 30} {
		var sizes []int
		var answers []string
		for i := range 300 {
			n := 1 + i%40
			if i%60 == 59 {
				n = 1500 * (1 + i/60)
			}
			answer := inOne(k.body([]any{groups(n)}))
			if i%2 == 1 {
				answer = inPieces(k.body([]any{groups(n)}), 1+i*100)
			}
			sizes, answers = append(sizes, n), append(answers, answer)
		}
		hand := handFor(t)
		connections := answered(hand, piece, answers...)
		for i, n := range sizes {
			if got, err := hand.ProductsByCategory(t.Context()); err != nil || !slices.Equal(got, groups(n)) {
				t.Fatalf("answer %d, with %d groups: %d came, %v", i, n, len(got), err)
			}
		}
		if *connections != 1 {
			t.Errorf("%d connections", *connections)
		}
	}
}

// changedOnce gives every text that's a little different from this one: a byte, a value, a name or a whole list was lost, doubled or replaced.
func changedOnce(s string) iter.Seq[string] {
	return func(yield func(string) bool) {
		for i := range len(s) + 1 {
			if i < len(s) && !(yield(s[:i]) && yield(s[:i]+s[i+1:]) && yield(s[:i+1]+s[i:])) {
				return
			}
			for _, x := range []string{"0", "1", "9", "-", ".", "e", "E", `"`, "[", "]", "{", "}", ",", ":", `\`, " ", "\n", "a", "A", "é", "\x00", "\xc3", "\xff"} {
				if !yield(s[:i]+x+s[i:]) || i < len(s) && !yield(s[:i]+x+s[i+1:]) {
					return
				}
			}
		}
		for _, part := range []string{`"[^"]*"|-?\d+|true`, `,?"[^"]*"`, `,-?\d+`, `\[[^][]*\],?`, `,?\{[^{}]*\}`, `\[.*\]`, `,"rows":\[.*\]`, `"[a-z]*":[^,]*,?`} {
			for _, at := range regexp.MustCompile(part).FindAllStringIndex(s, -1) {
				was := s[at[0]:at[1]]
				for _, x := range []string{"", "null", "0", "-1", "-0", "007", "1.0", "1e2", "99999999999999999999", `"1"`, `""`, `"x"`, "true", "false", "[]", "[[]]", "[null]", "{}",
					was + was, was + "," + was, "[" + was + "]", strings.ToUpper(was), " " + was, was + `,"more":1`, `"int?"`, `"decimal"`, `"text"`, `"int"`, `"id"`} {
					if !yield(s[:at[0]] + x + s[at[1]:]) {
						return
					}
				}
			}
		}
	}
}

// otherColumns gives the same answer with a column gone, doubled, added or moved, both in its name and in the rows.
func otherColumns(t *testing.T, body string) (out []string) {
	var a struct {
		Columns []json.RawMessage
		Rows    [][]json.RawMessage
		Changed int
	}
	if err := json.Unmarshal([]byte(body), &a); err != nil {
		t.Fatal(err)
	}
	change := func(how func(row []json.RawMessage, extra string) []json.RawMessage) {
		b, _ := json.Marshal(how(slices.Clone(a.Columns), `{"name":"more","type":"int"}`))
		rows := []string{}
		for _, r := range a.Rows {
			row, _ := json.Marshal(how(slices.Clone(r), "1"))
			rows = append(rows, string(row))
		}
		out = append(out, fmt.Sprintf(`{"columns":%s,"rows":[%s],"changed":%d,"complete":true}`, b, strings.Join(rows, ","), a.Changed))
	}
	for i := range a.Columns {
		change(func(r []json.RawMessage, _ string) []json.RawMessage { return slices.Delete(r, i, i+1) })
		change(func(r []json.RawMessage, _ string) []json.RawMessage { return slices.Insert(r, i, r[i]) })
		change(func(r []json.RawMessage, extra string) []json.RawMessage {
			return slices.Insert(r, i, json.RawMessage(extra))
		})
		change(func(r []json.RawMessage, extra string) []json.RawMessage { return append(r, json.RawMessage(extra)) })
		if i > 0 {
			change(func(r []json.RawMessage, _ string) []json.RawMessage { r[0], r[i] = r[i], r[0]; return r })
		}
	}
	return out
}

func nothingIn(v []any) bool {
	return !slices.ContainsFunc(v, func(x any) bool { return !reflect.ValueOf(x).IsZero() })
}

// Whatever it takes has to be byte for byte what the server writes for the values that it gave. So it can't have guessed, or passed over anything.
func TestTheClientByHandTakesNothingElse(t *testing.T) {
	hand, random := handFor(t), rand.New(rand.NewPCG(1, 2))
	for _, k := range everyAnswer {
		took, refused := 0, 0
		try := func(body string) {
			hand.Close()
			answered(hand, 1<<20, inOne(body))
			got, err := k.ask(hand)
			switch {
			case err == nil && k.body(got) != body:
				t.Fatalf("%s: it took %+v from %s", k.workload, got, body)
			case err != nil && (!errors.Is(err, errBadAnswer) || !errors.Is(err, errUnknown) || !nothingIn(got)):
				t.Fatalf("%s: it says %v, and %+v, about %s", k.workload, err, got, body)
			case err != nil:
				refused++
				return
			}
			if took++; took%10 == 0 { // the other client has to agree
				if theirs, err := k.ask(twiceFor(t, 1<<20, inOne(body))); err != nil || !reflect.DeepEqual(got, theirs) {
					t.Fatalf("%s: together they say %+v, %v about %s", k.workload, theirs, err, body)
				}
			}
		}
		for _, right := range k.right {
			body := k.body(right)
			var changes []string
			for s := range changedOnce(body) {
				changes = append(changes, s)
				try(s)
			}
			for range 20_000 { // twice: the change is in the front part of one, and the back part of another
				a, b := changes[random.IntN(len(changes))], changes[random.IntN(len(changes))]
				i := random.IntN(len(body))
				try(a[:min(i, len(a))] + b[min(i, len(b)):])
			}
			if strings.HasPrefix(body, `{"columns"`) {
				for _, s := range otherColumns(t, body) {
					before := refused
					if try(s); refused == before {
						t.Errorf("%s: it took other columns: %s", k.workload, s)
					}
				}
			}
		}
		if took < 5 || refused < 1000 {
			t.Errorf("%s: %d were taken and %d refused, so this shows little", k.workload, took, refused)
		}
	}
}

func TestAnAnswerThatStopsEarly(t *testing.T) {
	hand := handFor(t)
	for _, k := range everyAnswer {
		body := k.body(k.right[0])
		for _, answer := range []string{inOne(body), inPieces(body, 30)} {
			for i := range answer {
				hand.Close()
				answered(hand, 1<<20, answer[:i])
				if got, err := k.ask(hand); !errors.Is(err, errUnknown) || !nothingIn(got) {
					t.Fatalf("%s: it says %+v, %v after %q", k.workload, got, err, answer[:i])
				}
			}
		}
	}
}

func TestWhatHTTPSaysAroundTheAnswer(t *testing.T) {
	k := everyAnswer[slices.IndexFunc(everyAnswer, func(k known) bool { return k.workload == "reachable_3" })]
	right := k.right[0]
	body := k.body(right)
	hand := handFor(t)
	took := 0
	for _, good := range []string{inOne(body), inPieces(body, 30)} {
		for s := range changedOnce(good) {
			for _, piece := range []int{3, 1 << 20} {
				hand.Close()
				answered(hand, piece, s)
				got, err := k.ask(hand)
				if err != nil {
					continue
				}
				took++
				want := body // Go refuses some headers that don't matter to us
				if r, err := http.ReadResponse(bufio.NewReader(strings.NewReader(s)), nil); err == nil {
					if b, err := io.ReadAll(r.Body); err == nil {
						want = string(b)
					}
				}
				if k.body(got) != want {
					t.Fatalf("it took %+v from %q", got, s)
				}
			}
		}
	}
	if took < 100 {
		t.Errorf("it only took %d of them, so this shows little", took)
	}
	more := func(line string) string { return strings.Replace(inOne(body), "\r\n\r\n", "\r\n"+line+"\r\n\r\n", 1) }
	length := func(n string) string { return headers + "Content-Length:" + n + "\r\n\r\n" + body }
	n := len(body)
	for name, answer := range map[string]string{
		"too short":            length(fmt.Sprint(n - 1)),
		"too long":             length(fmt.Sprint(n + 1)),
		"no length":            headers + "\r\n" + body,
		"an empty length":      length(""),
		"a length with a sign": length(fmt.Sprintf("+%d", n)),
		"below zero":           length(fmt.Sprint(-n)),
		"not a number":         length(fmt.Sprintf("%d, %d", n, n)),
		"a huge one":           length("99999999999999999999999"),
		"two lengths":          more(fmt.Sprintf("Content-Length: %d", n)),
		"both ways":            more("Transfer-Encoding: chunked"),
		"another way":          headers + "Transfer-Encoding: gzip, chunked\r\n\r\n" + inPieces(body, 30)[strings.Index(inPieces(body, 30), "\r\n\r\n")+4:],
		"packed":               more("Content-Encoding: gzip"),
		"no line":              more("this isn't a header"),
		"a space too many":     more("Content-Length : 5"),
		"a line in two":        more("Date: x\n  Content-Length: 5"),
		"other type":           strings.Replace(inOne(body), "application/json", "text/html", 1),
		"no type":              strings.Replace(inOne(body), "Content-Type: application/json\r\n", "", 1),
		"two types":            more("Content-Type: application/cbor"),
		"old HTTP":             strings.Replace(inOne(body), "HTTP/1.1", "HTTP/1.0", 1),
		"no HTTP":              "SSH-2.0-OpenSSH_10\r\n\r\n",
		"not a status":         strings.Replace(inOne(body), "200", "2x0", 1),
		"a first part":         "HTTP/1.1 100 Continue\r\n\r\n" + inOne(body),
		"it failed":            strings.Replace(inOne(body), "200 OK", "500 Internal Server Error", 1),
		"it's elsewhere":       strings.Replace(inOne(body), "200 OK", "302 Found", 1),
		"some of it":           strings.Replace(inOne(body), "200 OK", "206 Partial Content", 1),
		"one more byte":        inOne(body) + "x",
		"one more line":        inOne(body) + "\r\n",
		"one more answer":      inOne(body) + inOne(body),
		"a long piece":         strings.Replace(inPieces(body, 30), "\r\n1e\r\n", "\r\n1f\r\n", 1),
		"a short piece":        strings.Replace(inPieces(body, 30), "\r\n1e\r\n", "\r\n1d\r\n", 1),
		"no last piece":        strings.TrimSuffix(inPieces(body, 30), "0\r\n\r\n"),
		"a piece below zero":   strings.Replace(inPieces(body, 30), "\r\n1e\r\n", "\r\n-1e\r\n", 1),
		"a header at the end":  strings.TrimSuffix(inPieces(body, 30), "\r\n") + "Content-Length: 5\r\n\r\n",
		"endless headers":      headers + strings.Repeat("a: b\r\n", 10_000) + "\r\n",
	} {
		hand.Close()
		answered(hand, 1<<20, answer)
		if got, err := k.ask(hand); !errors.Is(err, errUnknown) || !nothingIn(got) {
			t.Errorf("%s: it says %+v, %v", name, got, err)
		} else if name != "too long" && name != "no last piece" && name != "a long piece" && !errors.Is(err, errBadAnswer) { // for those three, more could have come
			t.Errorf("%s: that's no wrong answer: %v", name, err)
		}
		if hand.conn != nil {
			t.Errorf("%s: it would use that connection again", name)
		}
	}
	// What comes later than its answer is noticed by the next request.
	for _, extra := range []string{"x", "\r\n", "0\r\n\r\n", body} {
		answered(hand, len(inOne(body)), inOne(body)+extra, inOne(body))
		if got, err := k.ask(hand); err != nil || !reflect.DeepEqual(got, right) {
			t.Fatal(got, err)
		}
		if got, err := k.ask(hand); !errors.Is(err, errBadAnswer) {
			t.Errorf("after %q, the next one says %+v, %v", extra, got, err)
		}
	}
	// Some servers say that they'll close. Then the next request needs another connection.
	connections := answered(hand, 1<<20, more("Connection: close"), inOne(body))
	for range 2 {
		if got, err := k.ask(hand); err != nil || !reflect.DeepEqual(got, right) {
			t.Fatal(got, err)
		}
	}
	if *connections != 2 {
		t.Errorf("%d connections, and the first one was going to close", *connections)
	}
	hand.Close()
}

func TestWhatTheServerRefuses(t *testing.T) {
	refused := func(code, more string) string {
		body := fmt.Sprintf(`{"error":{"code":"%s","message":"no \"such\" thing","settled":false%s}}`, code, more)
		return strings.Replace(inOne(body), "200 OK", "409 Conflict", 1)
	}
	const certain = `,"maybe_done":false`
	for _, k := range everyAnswer {
		half := strings.Split(k.body(k.right[0]), `,"changed"`)[0] + `,"error":{"code":"time_limit","message":"too long"%s}}`
		for more, unknown := range map[string]bool{certain: false, `,"maybe_done":true`: true, "": true, `,"maybe_done":null`: true} {
			answers := []string{refused("time_limit", more)}
			if strings.HasPrefix(half, `{"columns"`) {
				answers = append(answers, inOne(fmt.Sprintf(half, more)), inPieces(fmt.Sprintf(half, more), 20)) // after some good rows
			}
			for _, answer := range answers {
				for _, c := range []Client{handFor(t), twiceFor(t, 1<<20, answer)} {
					if hand, ok := c.(*byHand); ok {
						answered(hand, 1<<20, answer)
					}
					got, err := k.ask(c)
					var e *hemolithError
					if !errors.As(err, &e) || e.Code != "time_limit" || errors.Is(err, errUnknown) != unknown || !nothingIn(got) {
						t.Errorf("%s: %T says %+v, %v about %s", k.workload, c, got, err, answer)
					}
				}
			}
		}
		// Only these two have an answer of their own, and only if nothing can have happened.
		for _, code := range []string{"not_one", "missing_row"} {
			for _, more := range []string{certain, ""} {
				got, err := k.ask(twiceFor(t, 1<<20, refused(code, more)))
				switch {
				case more == "":
					if !errors.Is(err, errUnknown) {
						t.Errorf("%s: %s without maybe_done gives %+v, %v", k.workload, code, got, err)
					}
				case k.workload == "place_order" && code == "not_one":
					if err != nil || got[1] != false {
						t.Errorf("a product that's short gives %+v, %v", got, err)
					}
				case (k.workload == "place_order" || k.workload == "insert_order") && code == "missing_row":
					if !errors.Is(err, errNoCustomer) {
						t.Errorf("%s for nobody gives %+v, %v", k.workload, got, err)
					}
				case !refusedWith(err, code):
					t.Errorf("%s: %s gives %+v, %v", k.workload, code, got, err)
				}
			}
		}
	}
}

// ------------------------------------------------------------ its connection

func TestWhenTheClientByHandConnectsAgain(t *testing.T) {
	hand := handFor(t)
	answer := inOne(`{"changed":1,"complete":true}`)
	refused := strings.Replace(inOne(`{"error":{"code":"busy","message":"later","maybe_done":false}}`), "200 OK", "503 Busy", 1)
	other := inOne(`{"changed":2,"complete":true}`)
	connections := answered(hand, 1<<20, answer, answer, answer[:20], answer, refused, answer, other, answer, strings.Replace(other, "200 OK", "503 Busy", 1), answer)
	for i, want := range []int{1, 2, 2, 3, 3, 3, 3, 4, 4, 5} { // after a refusal, the connection is as good as before. After an answer that isn't one, it's not
		if i == 1 {
			hand.used = time.Now().Add(-idleFor - time.Second) // the server may be closing it by now
		}
		if err := hand.InsertOrder(t.Context(), newOne); (err != nil) != (i > 0 && i%2 == 0) || *connections != want {
			t.Fatalf("request %d: %v, on connection %d", i, err, *connections)
		}
	}
	hand.Close()
	hand.dial = func(context.Context) (net.Conn, error) { return nil, errors.New("nobody's there") }
	if err := hand.InsertOrder(t.Context(), newOne); err == nil || errors.Is(err, errUnknown) {
		t.Errorf("nothing was sent, so it's certain that nothing was saved: %v", err)
	}
	o := newOne
	for _, note := range []string{`a "word"`, `a\b`, "two\nlines", "\xff"} {
		o.Note = note
		if err := hand.InsertOrder(t.Context(), o); err == nil || !strings.Contains(err.Error(), "plain text") {
			t.Errorf("a note with %q: %v", note, err)
		}
	}
}

func TestARequestEndsWithItsContext(t *testing.T) {
	hand := handFor(t)
	answering := true
	connections := 0
	hand.dial = func(context.Context) (net.Conn, error) {
		connections++
		mine, server := net.Pipe()
		t.Cleanup(func() { server.Close() })
		go func() {
			for in := make([]byte, 1<<20); ; {
				if _, err := server.Read(in); err != nil {
					return
				}
				if answering {
					io.WriteString(server, inOne(`{"changed":1,"complete":true}`))
				}
			}
		}()
		return mine, nil
	}
	short, stop := context.WithTimeout(t.Context(), time.Minute)
	if err := hand.InsertOrder(short, newOne); err != nil {
		t.Fatal(err)
	}
	stop() // it's over for the next request on this connection
	if err := hand.InsertOrder(t.Context(), newOne); err != nil || connections != 1 {
		t.Fatal(err, connections)
	}
	hand.Close()
	answering = false // from the next connection on
	for _, limited := range []bool{true, false} {
		ctx, stop := context.WithCancel(t.Context())
		if limited {
			ctx, stop = context.WithTimeout(t.Context(), 30*time.Millisecond)
		} else {
			time.AfterFunc(30*time.Millisecond, stop)
		}
		began := time.Now()
		if err := hand.InsertOrder(ctx, newOne); !errors.Is(err, errUnknown) || time.Since(began) > 20*time.Second {
			t.Errorf("%v after %v", err, time.Since(began))
		}
		stop()
		if err := hand.InsertOrder(ctx, newOne); err == nil {
			t.Error("the context had ended before it asked")
		}
	}
	hand.Close()
	answering = true
	if err := hand.InsertOrder(t.Context(), newOne); err != nil {
		t.Error(err)
	}
	hand.Close()
}

// ------------------------------------------------------------ comparing the two

func TestTwoClientsThatDontAgree(t *testing.T) {
	for _, k := range everyAnswer {
		if k.right[0] == nil {
			continue // an insert has no values
		}
		answer := inOne(k.body(k.right[0]))
		both := twiceFor(t, 1<<20, answer)
		_, err := both.ask(func(c Client) ([]any, error) {
			got, err := k.ask(c)
			if c == Client(both.library) { // it read something else
				switch v := got[0].(type) {
				case int64:
					got[0] = v + 1
				case bool:
					got[0] = !v
				default:
					got[0] = reflect.Zero(reflect.TypeOf(v)).Interface()
				}
			}
			return got, err
		})
		if !errors.Is(err, errBadAnswer) {
			t.Errorf("%s: the two read different things, and it says %v", k.workload, err)
		}
		both = twiceFor(t, 1<<20, answer)
		if _, err = both.ask(func(c Client) ([]any, error) {
			got, err := k.ask(c)
			if c == Client(both.library) {
				err = errors.New("I can't read that")
			}
			return got, err
		}); !errors.Is(err, errBadAnswer) {
			t.Errorf("%s: only one of them could read it, and it says %v", k.workload, err)
		}
	}
	for name, change := range map[string]func(*twice){
		"another text":     func(b *twice) { b.library.db.queries["order_by_id"] += " " },
		"another password": func(b *twice) { b.library.db.login += "x" },
		"another number": func(b *twice) {
			b.hand.questions["order_by_id"].start = append(b.hand.questions["order_by_id"].start, `,"time_limit_ms":5`...)
		},
		"another way":   func(b *twice) { b.hand.head = bytes.Replace(b.hand.head, []byte("/json"), []byte("/cbor"), 1) },
		"another place": func(b *twice) { b.hand.head = bytes.Replace(b.hand.head, []byte("/query"), []byte("/manage"), 1) },
	} {
		k := everyAnswer[0]
		both := twiceFor(t, 1<<20, inOne(k.body(k.right[0])))
		change(both)
		if _, err := k.ask(both); !errors.Is(err, errBadAnswer) || !strings.Contains(err.Error(), "asked for different things") {
			t.Errorf("with %s it says %v", name, err)
		}
	}
}

func TestIDsMadeByHand(t *testing.T) {
	random := rand.New(rand.NewPCG(3, 4))
	for i := range 20_000 {
		n := int64(i)
		if i%2 == 1 {
			n = random.Int64N(1 << 40)
		}
		id := string(appendID(nil, n))
		if back, ours := readID([]byte(id)); id != hemolithID(n) || back != n || !ours {
			t.Fatalf("%d is %s and not %s, and that's read as %d, %v", n, id, hemolithID(n), back, ours)
		}
	}
}

func TestWhenBothClientsRead(t *testing.T) {
	spec, there := adapters["hemolith-by-hand"]
	if !there || spec.spec.SameServerAs != "hemolith" {
		t.Fatal(spec)
	}
	for _, timed := range []bool{true, false} {
		d, err := openDB(t.Context(), "hemolith-by-hand", Config{Settings: "../settings", Timed: timed})
		if err != nil {
			t.Fatal(err)
		}
		c, _ := d.Client(t.Context())
		if _, both := c.(*twice); both == timed {
			t.Errorf("timed %v, and it's %T", timed, c)
		}
	}
	if _, err := openDB(t.Context(), "hemolith-by-hand", Config{Settings: "../settings", Options: map[string]string{"feed": "client"}}); err == nil {
		t.Error("it can't ask for the feed in that way")
	}
}
