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
	"sync/atomic"
	"testing"
	"time"
)

// canned is a connection to a server that knows beforehand what it'll say. Each request gets the next of its answers, a few bytes at a time.
type canned struct {
	net.Conn
	answers []string
	piece   int
	asked   bytes.Buffer
	coming  []string // each only starts to come when the one before has been read
}

// yours stands for the name of the request that's being answered, and later for a wait until everything before it has been read.
const yours, later = "YOURS", "|later|"

var nameSent = regexp.MustCompile("(?m)^" + requestName + ": (.+)\r$")

func (c *canned) Write(b []byte) (int, error) {
	if len(c.answers) > 0 {
		answer := c.answers[0]
		if name := nameSent.FindSubmatch(b); name != nil {
			answer = strings.ReplaceAll(answer, yours, string(name[1]))
		}
		c.coming = append(c.coming, strings.Split(answer, later)...)
		c.answers = c.answers[1:]
	}
	return c.asked.Write(b)
}

func (c *canned) Read(b []byte) (int, error) {
	for len(c.coming) > 0 && c.coming[0] == "" {
		c.coming = c.coming[1:]
	}
	if len(c.coming) == 0 { // the connection has ended
		return 0, io.EOF
	}
	n := copy(b[:min(len(b), c.piece)], c.coming[0])
	c.coming[0] = c.coming[0][n:]
	return n, nil
}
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

// eachWay gives the client by hand, and the two together, with these answers for each.
func eachWay(t *testing.T, answers ...string) []Client {
	hand := handFor(t)
	answered(hand, 1<<20, answers...)
	return []Client{hand, twiceFor(t, 1<<20, answers...)}
}

const headers = "HTTP/1.1 200 OK\r\nDate: Thu, 31 Dec 2026 12:00:00 GMT\r\nContent-Type: application/json\r\nCache-Control: no-store\r\n" + requestName + ": " + yours + "\r\n"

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
			for _, x := range []string{"0", "1", "-", ".", "e", `"`, "[", "]", "}", ",", `\`, " ", "\n", "A", "\x00", "\xff"} {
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
	for _, k := range everyAnswer {
		t.Run(k.workload, func(t *testing.T) { t.Parallel(); takesNothingElse(t, k) })
	}
}

func takesNothingElse(t *testing.T, k known) {
	hand, random := handFor(t), rand.New(rand.NewPCG(1, 2))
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
		for range 5000 { // twice: the change is in the front part of one, and the back part of another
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

// These are the ones that matter most, so they don't depend on what the changes above happen to reach.
func TestWhatNoAnswerMayBe(t *testing.T) {
	for _, k := range everyAnswer {
		body := k.body(k.right[0])
		if !strings.HasSuffix(body, `,"complete":true}`) {
			t.Fatal(body)
		}
		start := strings.TrimSuffix(body, `,"complete":true}`)
		for _, wrong := range []string{start + "}", start + `,"complete":false}`, start + `,"complete":null}`, start + `,"complete":1}`, start, body + "x", body + " ", body + body, "null", ""} {
			for _, c := range eachWay(t, inOne(wrong)) {
				if got, err := k.ask(c); !errors.Is(err, errBadAnswer) || !errors.Is(err, errUnknown) || !nothingIn(got) {
					t.Errorf("%s: %T says %+v, %v about %s", k.workload, c, got, err, wrong)
				}
			}
		}
	}
	// The server writes any number that's further from zero than this as text.
	for _, n := range []int64{1<<53 - 1, 1 << 53, -(1<<53 - 1), -(1 << 53)} {
		fine := n%2 != 0
		for _, c := range eachWay(t, inOne(table(`{"name":"people","type":"int"}`, 0, []any{n}))) {
			if got, err := c.Reachable3(t.Context(), 266); fine && (got != n || err != nil) || !fine && (got != 0 || !errors.Is(err, errBadAnswer)) {
				t.Errorf("%T reads %d as %d, %v", c, n, got, err)
			}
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
				r, err := http.ReadResponse(bufio.NewReader(strings.NewReader(s)), nil) // Go's own library has to take it too, and see the same in it
				if err != nil {
					t.Fatalf("it took %+v from %q, and Go says %v", got, s, err)
				}
				if b, err := io.ReadAll(r.Body); err != nil || k.body(got) != string(b) {
					t.Fatalf("it took %+v from %q, where Go sees %q, %v", got, s, b, err)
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
		"both ways, in pieces": strings.Replace(inPieces(body, 30), "\r\n\r\n", fmt.Sprintf("\r\nContent-Length: %d\r\n\r\n", n), 1),
		"a tab in a name":      more("Content-Length\t: 5"),
		"a tab in another":     more("Transfer-Encoding\t: chunked"),
		"no name":              more(": 5"),
		"no colon":             more("nothing"),
		"another way":          headers + "Transfer-Encoding: gzip, chunked\r\n\r\n" + inPieces(body, 30)[strings.Index(inPieces(body, 30), "\r\n\r\n")+4:],
		"packed":               more("Content-Encoding: gzip"),
		"no line":              more("this isn't a header"),
		"a space too many":     more("Content-Length : 5"),
		"a line in two":        more("Date: x\n  Content-Length: 5"),
		"other type":           strings.Replace(inOne(body), "application/json", "text/html", 1),
		"no type":              strings.Replace(inOne(body), "Content-Type: application/json\r\n", "", 1),
		"two types":            more("Content-Type: application/cbor"),
		"the same type twice":  more("Content-Type: application/json"),
		"somebody else's":      strings.Replace(inOne(body), yours, "SOMEBODY", 1),
		"nobody's":             strings.Replace(inOne(body), requestName, "X-Other", 1),
		"yours and another's":  more(requestName + ": SOMEBODY"),
		"yours and a bit":      strings.Replace(inOne(body), yours, yours+"\u00a0", 1), // a space, but not the ordinary one
		"a length and a bit":   length(fmt.Sprintf("%d\u00a0", n)),
		"an odd sign":          more("Date: x\x7f"),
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
		"a piece without end":  strings.Replace(inPieces(body, 30), body[:30]+"\r\n", body[:30]+"xx", 1),
		"a long length":        strings.Replace(inPieces(body, 30), "\r\n1e\r\n", "\r\n"+strings.Repeat("0", 20)+"1e\r\n", 1),
		"no last piece":        strings.TrimSuffix(inPieces(body, 30), "0\r\n\r\n"),
		"a piece below zero":   strings.Replace(inPieces(body, 30), "\r\n1e\r\n", "\r\n-1e\r\n", 1),
		"a header at the end":  strings.TrimSuffix(inPieces(body, 30), "\r\n") + "Content-Length: 5\r\n\r\n",
		"endless headers":      headers + strings.Repeat("a: b\r\n", 10_000) + "\r\n",
		"headers without end":  headers + strings.Repeat("a: b\r\n", 10_000),
		"too many headers":     strings.Replace(inOne(body), "\r\n\r\n", "\r\n"+strings.Repeat("a: b\r\n", 3000)+"\r\n", 1),
	} {
		for _, piece := range []int{100, 1 << 20} { // what's an answer can't depend on how it's cut up on the way
			hand.Close()
			answered(hand, piece, answer)
			if got, err := k.ask(hand); !errors.Is(err, errUnknown) || !nothingIn(got) {
				t.Errorf("%s: it says %+v, %v", name, got, err)
			} else if !slices.Contains([]string{"too long", "no last piece", "a long piece", "somebody else's", "nobody's", "a first part"}, name) && !errors.Is(err, errBadAnswer) {
				t.Errorf("%s: that's no wrong answer: %v", name, err) // for the first three more could have come, and the others don't have our name
			}
			if hand.conn != nil && piece > len(answer) {
				t.Errorf("%s: it would use that connection again", name)
			}
		}
	}
	// What comes later than its answer is noticed by the next request.
	for _, extra := range []string{"x", "\r\n", "0\r\n\r\n", body} {
		hand.Close()
		answered(hand, 1<<20, inOne(body)+later+extra, inOne(body))
		if got, err := k.ask(hand); err != nil || !reflect.DeepEqual(got, right) {
			t.Fatal(got, err)
		}
		if got, err := k.ask(hand); !errors.Is(err, errBadAnswer) {
			t.Errorf("after %q, the next one says %+v, %v", extra, got, err)
		}
	}
	// Some servers say that they'll close. Then the next request needs another connection.
	hand.Close()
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

// A second answer to the request before can look like the answer to this one. Only its name shows that it isn't, and then nobody knows what this one did.
func TestALateAnswerSettlesNothing(t *testing.T) {
	done := inOne(`{"changed":1,"complete":true}`)
	refused := strings.Replace(inOne(`{"error":{"code":"missing_row","message":"m","settled":false,"maybe_done":false}}`), "200 OK", "409 Conflict", 1)
	for _, late := range []string{done, refused} {
		for _, c := range eachWay(t, done+later+late, "", done) {
			for i, unknown := range []bool{false, true, false} { // the third request goes over a new connection
				if err := c.InsertOrder(t.Context(), newOne); errors.Is(err, errUnknown) != unknown || (err != nil) != unknown || errors.Is(err, errBadAnswer) {
					t.Errorf("%T, request %d: %v, with %q coming late", c, i, err, late)
				}
			}
		}
	}
	// Today's client reads from a real connection, so it's asked by itself.
	c := handFor(t).db.client()
	another := "\r\n" + requestName + ": "
	for name, unknown := range map[string]bool{"SOMEBODY": true, "": true, yours: false, yours + another + "SOMEBODY": true, "SOMEBODY" + another + yours: true} {
		c.http.Transport = answering(func(r *http.Request) string {
			return strings.ReplaceAll(strings.Replace(done, yours, name, 1), yours, r.Header.Get(requestName))
		})
		if err := c.InsertOrder(t.Context(), newOne); errors.Is(err, errUnknown) != unknown || (err != nil) != unknown {
			t.Errorf("today's client says %v about an answer to %q", err, name)
		}
	}
}

// answering is a server for today's client, without a network.
type answering func(*http.Request) string

func (a answering) RoundTrip(r *http.Request) (*http.Response, error) {
	return http.ReadResponse(bufio.NewReader(strings.NewReader(a(r))), r)
}

func TestWhatTheServerRefuses(t *testing.T) {
	refused := func(code, more string) string {
		body := fmt.Sprintf(`{"error":{"code":"%s","message":"no \"such\" thing","settled":false%s}}`, code, more)
		return strings.Replace(inOne(body), "200 OK", "409 Conflict", 1)
	}
	const certain = `,"maybe_done":false`
	for _, k := range everyAnswer {
		half := strings.Split(k.body(k.right[0]), `,"changed"`)[0] + `,"error":{"code":"time_limit","message":"too long","settled":false%s}}`
		for more, unknown := range map[string]bool{certain: false, `,"maybe_done":true`: true, "": true} {
			answers := []string{refused("time_limit", more)}
			if strings.HasPrefix(half, `{"columns"`) {
				answers = append(answers, inOne(fmt.Sprintf(half, more)), inPieces(fmt.Sprintf(half, more), 20)) // after some good rows
			}
			for _, answer := range answers {
				for _, c := range eachWay(t, answer) {
					got, err := k.ask(c)
					var e *hemolithError
					if !errors.As(err, &e) || e.Code != "time_limit" || errors.Is(err, errUnknown) != unknown || !nothingIn(got) {
						t.Errorf("%s: %T says %+v, %v about %s", k.workload, c, got, err, answer)
					}
				}
			}
		}
		// Only these have an answer of their own, and only if nothing can have happened.
		for _, code := range []string{"not_one", "missing_row", "id_taken"} {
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
				case k.workload == "insert_order" && code == "id_taken":
					if !errors.Is(err, errIDTaken) {
						t.Errorf("an ID that's taken gives %+v, %v", got, err)
					}
				case !refusedWith(err, code):
					t.Errorf("%s: %s gives %+v, %v", k.workload, code, got, err)
				}
			}
		}
	}
}

// Whether something may have happened depends on this, so nothing in it may be there twice, missing or of another type.
func TestARefusalThatIsntOne(t *testing.T) {
	at := func(text string) string {
		return `{"error":{"code":"not_one","message":"m \"é\" \n","settled":false,"maybe_done":false` + text + `}}`
	}
	whole := func(answer string) error {
		hand := handFor(t)
		answered(hand, 1<<20, answer)
		_, ok, err := hand.PlaceOrder(t.Context(), newOne, []Item{{1, 2}})
		if ok || (errors.Is(err, errBadAnswer) && hand.conn != nil) {
			t.Errorf("placed is %v, and the connection is %v, after %s", ok, hand.conn, answer)
		}
		return err
	}
	with := func(status, body string) string { return strings.Replace(inOne(body), "200 OK", status, 1) }
	ask := func(body string) error { return whole(with("409 Conflict", body)) }
	place := `,"position":{"start":87,"end":94,"line":2,"column":12}`
	for _, good := range []string{at(""), at(place), at(place + `,"details":{"found":0,"list":[1,{"a":"}}"}]}`), at(`,"details":{}`)} {
		if err := ask(good); err != nil {
			t.Errorf("that's how the server says that there isn't enough: %v from %s", err, good)
		}
	}
	for _, bad := range []string{
		at(`,"maybe_done":true`), at(`,"maybe_done":false`), at(`,"details":{},"maybe_done":true`), at(place + place), at(`,"details":{`), at(`,"details":[]`), at(`,"details":null`), at(`,"position":null`),
		at(`,"position":{"start":87}`), at("") + " ", at("") + at(""), at("")[:len(at(""))-1],
		strings.Replace(at(""), `{"error"`, `{"changed":3,"complete":true,"error"`, 1), strings.TrimSuffix(at(""), "}") + `,"changed":3,"complete":true}`,
		strings.Replace(at(""), `"m `, `null,"x":"`, 1), strings.Replace(at(""), `"maybe_done":false`, `"maybe_done":null`, 1), strings.Replace(at(""), `"maybe_done":false`, `"maybe_done":0`, 1),
		strings.Replace(at(""), `"maybe_done":false`, `"maybe_done":"false"`, 1), strings.Replace(at(""), `"settled":false,`, "", 1), strings.Replace(at(""), `"not_one"`, "null", 1), strings.Replace(at(""), `"not_one"`, `""`, 1),
		strings.Replace(at(""), `"code"`, `"Code"`, 1), strings.Replace(at(""), `"code":"not_one"`, `"code":"busy","code":"not_one"`, 1),
		`{"error":null}`, `{"error":"not_one"}`, `{}`, ``, `not_one`,
	} {
		if err := ask(bad); !errors.Is(err, errUnknown) || !errors.Is(err, errBadAnswer) {
			t.Errorf("it says %v about %s", err, bad)
		}
	}
	for _, status := range []string{"400 Bad Request", "500 Internal Server Error", "599 X"} {
		if err := whole(with(status, at(""))); err != nil {
			t.Errorf("after the status %s: %v", status, err)
		}
	}
	// With any other status it's no refusal, and for a first part (1xx) the real answer is still coming.
	saved := later + inOne(`{"columns":[{"name":"total","type":"int"}],"rows":[[5]],"changed":3,"complete":true}`)
	for _, status := range []string{"4x9 Conflict", "xxx Conflict", "-09 Conflict", "+09 Conflict", "000 X", "099 X", "100 Continue", "103 Early Hints", "201 Created", "204 No Content", "302 Found", "399 X", "600 X", "999 X"} {
		for _, answer := range []string{with(status, at("")), with(status, at("")) + saved, with(status, at(`,"maybe_done":true`))} {
			if err := whole(answer); !errors.Is(err, errUnknown) || !errors.Is(err, errBadAnswer) {
				t.Errorf("it says %v after the status %s", err, status)
			}
		}
	}
}

// ------------------------------------------------------------ its connection

func TestWhenTheClientByHandConnectsAgain(t *testing.T) {
	hand := handFor(t)
	answer := inOne(`{"changed":1,"complete":true}`)
	refused := strings.Replace(inOne(`{"error":{"code":"busy","message":"later","settled":false,"maybe_done":false}}`), "200 OK", "503 Busy", 1)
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
	var answers atomic.Bool
	var came, connections atomic.Int64
	answers.Store(true)
	hand.dial = func(context.Context) (net.Conn, error) {
		connections.Add(1)
		mine, server := net.Pipe()
		t.Cleanup(func() { server.Close() })
		go func() {
			for in := make([]byte, 1<<20); ; {
				n, err := server.Read(in)
				if err != nil {
					return
				}
				if came.Add(1); answers.Load() {
					io.WriteString(server, strings.Replace(inOne(`{"changed":1,"complete":true}`), yours, string(nameSent.FindSubmatch(in[:n])[1]), 1))
				}
			}
		}()
		return mine, nil
	}
	for range 3 { // once it's over, it doesn't matter to the next request on the same connection
		ctx, stop := context.WithCancel(t.Context())
		if err := hand.InsertOrder(ctx, newOne); err != nil || connections.Load() != 1 {
			t.Fatal(err, connections.Load())
		}
		stop()
		time.Sleep(5 * time.Millisecond) // so that whoever watches it has seen it
		sent := came.Load()
		if err := hand.InsertOrder(ctx, newOne); err == nil || errors.Is(err, errUnknown) || came.Load() != sent {
			t.Errorf("its context was over before it asked, and it says %v after sending %d", err, came.Load()-sent)
		}
	}
	hand.Close()
	answers.Store(false)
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
	}
	answers.Store(true)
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
		got, err := both.ask(func(c Client) ([]any, error) {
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
		if !errors.Is(err, errBadAnswer) || !nothingIn(got) {
			t.Errorf("%s: the two read different things, and it says %+v, %v", k.workload, got, err)
		}
		for _, says := range []error{errors.New("I can't read that"), fmt.Errorf("%w: %w", errUnknown, &hemolithError{Code: "x"})} {
			for _, byHand := range []bool{true, false} { // whichever of them says it, the other one could read it
				both := twiceFor(t, 1<<20, answer)
				got, err := both.ask(func(c Client) ([]any, error) {
					got, err := k.ask(c)
					if (c == Client(both.hand)) == byHand {
						err = says
					}
					return got, err
				})
				if !errors.Is(err, errBadAnswer) || !nothingIn(got) {
					t.Errorf("%s: only one of them says %v, and together it's %+v, %v", k.workload, says, got, err)
				}
			}
		}
	}
	for name, change := range map[string]func(*twice){
		"another text":     func(b *twice) { b.library.db.queries["order_by_id"] += " " },
		"another password": func(b *twice) { b.library.db.login += "x" },
		"another number": func(b *twice) {
			b.hand.questions["order_by_id"].start = append(b.hand.questions["order_by_id"].start, `,"time_limit_ms":5`...)
		},
		"another way":    func(b *twice) { b.hand.head = bytes.Replace(b.hand.head, []byte("/json"), []byte("/cbor"), 1) },
		"another method": func(b *twice) { b.hand.head = bytes.Replace(b.hand.head, []byte("POST"), []byte("PUT"), 1) },
		"another place":  func(b *twice) { b.hand.head = bytes.Replace(b.hand.head, []byte("/query"), []byte("/manage"), 1) },
	} {
		k := everyAnswer[0]
		both := twiceFor(t, 1<<20, inOne(k.body(k.right[0])))
		change(both)
		if got, err := k.ask(both); !errors.Is(err, errBadAnswer) || !nothingIn(got) || !strings.Contains(err.Error(), "asked for different things") {
			t.Errorf("with %s it says %v", name, err)
		}
	}
}

func TestRequestsNeedNames(t *testing.T) {
	read := func(name string) *http.Request {
		r, err := http.ReadRequest(bufio.NewReader(strings.NewReader("POST http://h/query HTTP/1.1\r\nHost: h\r\nAuthorization: a\r\nContent-Type: b\r\n" + requestName + ": " + name + "\r\nContent-Length: 2\r\n\r\n{}")))
		if err != nil {
			t.Fatal(err)
		}
		return r
	}
	if err := sameRequest(read("a"), read("b")); err != nil {
		t.Error(err)
	}
	if sameRequest(read(""), read("b")) == nil || sameRequest(read("a"), read("")) == nil {
		t.Error("one of them had no name")
	}
	hand, names := handFor(t), map[string]bool{}
	for range 3 {
		hand.Close()
		var last *canned
		hand.dial = func(context.Context) (net.Conn, error) {
			last = &canned{answers: slices.Repeat([]string{inOne(`{"changed":1,"complete":true}`)}, 40), piece: 1 << 20}
			return last, nil
		}
		for range 40 {
			if err := hand.InsertOrder(t.Context(), newOne); err != nil {
				t.Fatal(err)
			}
		}
		for _, name := range nameSent.FindAllSubmatch(last.asked.Bytes(), -1) {
			names[string(name[1])] = true
		}
	}
	if len(names) != 120 {
		t.Errorf("%d names for 120 requests", len(names))
	}
	for name := range names {
		if !regexp.MustCompile("^[A-Za-z0-9-]{1,64}$").MatchString(name) {
			t.Errorf("the server doesn't take %q as a name", name)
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
	d, err := openDB(t.Context(), "hemolith-by-hand", Config{Settings: "../settings", Options: map[string]string{"feed": "client"}})
	if err != nil {
		t.Fatal(err)
	}
	c, _ := d.Client(t.Context())
	c.(*twice).hand.dial = func(context.Context) (net.Conn, error) { return nil, errors.New("it asked") }
	if _, err := c.FriendFeed(t.Context(), 1); err == nil || !strings.Contains(err.Error(), "only asks for this in one request") {
		t.Errorf("it can't ask for the feed in that way, and it says %v", err)
	}
}

// The last rule is about an ID that's there already. Only a refusal for that reason shows that it holds, and not just any error.
func TestTheRulesNeedAClearRefusal(t *testing.T) {
	for err, fine := range map[error]bool{errIDTaken: true, fmt.Errorf("%w: gone", errUnknown): false, notExpected("rubbish"): false, fmt.Errorf("%w: rubbish", errBadAnswer): false, nil: false,
		errNoCustomer: false, &hemolithError{Code: "busy"}: false, errors.New("nothing was sent"): false} {
		_, problems, failed := checkRules(t.Context(), strictShop{taken: err}, &Work{customers: 5, prices: make([]int64, 9)})
		if failed != nil || (len(problems) == 0) != fine {
			t.Errorf("after %v: %v, %v", err, problems, failed)
		}
	}
}

// strictShop refuses whatever it should. How it refuses an ID that's taken is up to the test.
type strictShop struct {
	DB
	taken error
}

type strictClient struct {
	Client
	taken error
}

func (s strictShop) Client(context.Context) (Client, error)            { return strictClient{taken: s.taken}, nil }
func (s strictShop) Changes(context.Context) (map[string]int64, error) { return nil, nil }
func (c strictClient) Close() error                                    { return nil }

func (c strictClient) InsertOrder(_ context.Context, o Order) error {
	if o.ID == 1 {
		return c.taken
	}
	return errNoCustomer
}

func (c strictClient) PlaceOrder(_ context.Context, o Order, _ []Item) (int64, bool, error) {
	if o.Customer == 1 {
		return 0, false, nil
	}
	return 0, false, errNoCustomer
}
