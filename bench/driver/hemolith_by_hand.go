package main

// A second way to ask Hemolith, beside the one in hemolith.go: HTTP and JSON written and read by hand. It shows how much of a request's time is the
// client's own. It's only for these tests, and no library for apps.
//
// It knows the answers to the workloads byte for byte, apart from their values. Anything else is an error: another column, another type, `null`, an answer
// that stops early, or something after the end. A newer server may add a field that an app would skip, and then this stops with an error too.

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

func init() {
	s := adapters["hemolith"].spec // Go starts files in the order of their names, so it's there already
	s.Name, s.Label, s.SameServerAs = "hemolith-by-hand", "Hemolith, client by hand", "hemolith"
	s.Asked = "The same requests to the same server, from a client written by hand, only for these tests. It isn't a library that anybody can use in an app"
	s.Notes = []string{"It's the same server, with the same settings and data, as the one that's called Hemolith here. Only the client differs.",
		"Before the timings, both clients read every answer from the same bytes, and they had to agree."}
	register(s, func(ctx context.Context, c Config) (DB, error) {
		d, err := openHemolith(ctx, c)
		if err != nil {
			return nil, err
		}
		return &byHandDB{d.(*hemolithDB), c.Timed}, nil
	})
}

// byHandDB leaves loading and adding everything up to the other client, because nobody times those.
type byHandDB struct {
	*hemolithDB
	timed bool
}

func (d *byHandDB) Client(context.Context) (Client, error) {
	if d.timed {
		return newByHand(d.hemolithDB), nil
	}
	return newTwice(d.hemolithDB), nil
}

// ------------------------------------------------------------ what comes back

// columnsOf has the name and the type of every column that a question's answer must have.
var columnsOf = map[string][][2]string{
	"order_by_id":          {{"customer", "id"}, {"placed_at", "int"}, {"status", "text"}, {"total", "int"}, {"note", "text"}},
	"customer_by_email":    {{"id", "id"}, {"name", "text"}, {"city", "text"}, {"joined", "int"}, {"note", "text"}},
	"customer_orders":      {{"name", "text"}, {"newest", "list(id, int, text, int)"}},
	"products_by_category": {{"category", "text"}, {"products", "int"}, {"stock", "int"}, {"lowest", "int"}, {"highest", "int"}},
	"friends_of_friends":   {{"person", "id"}, {"shared", "int"}},
	"reachable_3":          {{"people", "int"}},
	"shortest_route":       {{"route", "list(id)"}},
	"friend_feed":          {{"id", "id"}, {"created_at", "int"}, {"author", "id"}, {"name", "text"}, {"text", "text"}, {"likes", "int"}},
	"place_order":          {{"total", "int"}},
	"insert_order":         nil, // these three have no rows
	"update_order":         nil,
	"delete_order":         nil,
}

// frontOf is how such an answer starts, up to its first row.
func frontOf(name string) string {
	if strings.HasPrefix(name, "place_order_") { // there's one for each number of lines
		name = "place_order"
	}
	columns, known := columnsOf[name]
	if !known {
		panic("nobody has said what the answer to " + name + " looks like")
	}
	if columns == nil {
		return "{"
	}
	var out []string
	for _, c := range columns {
		out = append(out, fmt.Sprintf(`{"name":"%s","type":"%s"}`, c[0], c[1]))
	}
	return `{"columns":[` + strings.Join(out, ",") + `],"rows":[`
}

// notExpected says that an answer came, and that it isn't one we know. If it was a write, nobody knows whether it was saved.
func notExpected(why string, a ...any) error {
	return fmt.Errorf("%w: %w: %s", errUnknown, errBadAnswer, fmt.Sprintf(why, a...))
}

// answer reads one from front to back. After the first thing that's wrong, every value is a zero and end gives the error. So nobody may use a value
// before end has said that all is well.
type answer struct {
	b     []byte
	at    int
	first bool // the next value is the first in its list, so there's no comma before it
	inRow bool
	inOne bool // in a small row, inside a list
	err   error
}

func (a *answer) fail(why string) {
	if a.err == nil {
		a.err = notExpected("%s at byte %d of %.300q", why, a.at, a.b)
	}
}

func (a *answer) see(s string) bool {
	if a.err == nil && len(a.b)-a.at >= len(s) && string(a.b[a.at:a.at+len(s)]) == s {
		a.at += len(s)
		return true
	}
	return false
}

func (a *answer) want(s string) {
	if !a.see(s) {
		a.fail("there's no " + s)
	}
}

// last wants this, and nothing after it.
func (a *answer) last(s string) {
	if a.want(s); a.at != len(a.b) {
		a.fail("there's more after the end")
	}
}

// next goes on to the next row, or past the end of the rows.
func (a *answer) next(inside *bool) bool {
	if *inside {
		if a.want("]"); a.see(",") {
			a.want("[")
		} else {
			a.want("]")
			*inside = false
		}
	} else if *inside = a.see("["); !*inside {
		a.want("]")
	}
	a.first = *inside
	return *inside && a.err == nil
}

func (a *answer) row() bool { return a.next(&a.inRow) }

// only is for an answer that can have one row at most. It says whether there was one, after read has read it.
func (a *answer) only(read func()) bool {
	if !a.row() {
		return false
	}
	read()
	if a.row() {
		a.fail("there's a second row")
	}
	return true
}

// list goes into a list of small rows, and item to the next of those.
func (a *answer) list() {
	a.comma()
	a.want("[")
}
func (a *answer) item() bool { return a.next(&a.inOne) }

func (a *answer) comma() {
	if !a.first {
		a.want(",")
	}
	a.first = false
}

// int reads a whole number. A bigger one than this comes as text, and nothing we ask for is that big.
const biggestInt = 1<<53 - 1

func (a *answer) int() (n int64) {
	a.comma()
	minus := a.see("-")
	from := a.at
	for a.at < len(a.b) && a.b[a.at]-'0' <= 9 {
		n = n*10 + int64(a.b[a.at]-'0')
		a.at++
	}
	if digits := a.at - from; a.err != nil || digits < 1 || digits > 16 || n > biggestInt || a.b[from] == '0' && (digits > 1 || minus) {
		a.fail("there's no whole number")
		return 0
	}
	if minus {
		return -n
	}
	return n
}

// text reads one without a `\` in it. None of our data needs that.
func (a *answer) text() string {
	a.comma()
	a.want(`"`)
	from, plain := a.at, true
	for ; a.at < len(a.b) && a.b[a.at] != '"'; a.at++ {
		c := a.b[a.at]
		if c < ' ' || c == '\\' {
			a.fail("there's a text that isn't plain")
			return ""
		}
		plain = plain && c < utf8.RuneSelf
	}
	s := a.b[from:a.at]
	if a.want(`"`); !plain && !utf8.Valid(s) {
		a.fail("there's a text that isn't UTF-8")
	}
	if a.err != nil {
		return ""
	}
	return string(s)
}

// id reads an ID as our number.
func (a *answer) id() int64 {
	a.comma()
	a.want(`"`)
	if a.err != nil || len(a.b)-a.at < idLength {
		a.fail("there's no ID")
		return 0
	}
	n, ours := readID(a.b[a.at : a.at+idLength])
	if !ours {
		a.fail("there's an ID that isn't one of ours")
		return 0
	}
	a.at += idLength
	a.want(`"`)
	return n
}

// end says whether that was all, and the answer whole. It gives how many rows were changed.
func (a *answer) end() (changed int64, err error) {
	if a.see(`,"error":`) { // it began well, and then something failed
		return 0, a.refusal()
	}
	return a.endAfter(`,"changed":`)
}

func (a *answer) endAfter(word string) (changed int64, err error) {
	a.want(word)
	a.first = true
	changed = a.int()
	a.last(`,"complete":true}`)
	return changed, a.err
}

// nothingChanged is end for a question.
func (a *answer) nothingChanged() error {
	changed, err := a.end()
	if err == nil && changed != 0 {
		a.fail("a question changed something")
		return a.err
	}
	return err
}

// refusal reads the answer to a request that failed. With any other status it's no refusal, whatever the body says: the real answer may still be coming.
func refusal(status int, body []byte) error {
	if status < 400 || status > 599 {
		return notExpected("it has the status %d", status)
	}
	a := answer{b: body}
	a.want(`{"error":`)
	return a.refusal()
}

// refusal reads an error, and then the answer has to end. Whether something may have happened depends on it, so it's as strict as for the rest.
func (a *answer) refusal() error {
	var e hemolithError
	a.first = true
	a.want(`{"code":`)
	if e.Code = a.text(); e.Code == "" {
		a.fail("there's no code")
	}
	a.want(`,"message":`)
	a.library('"', &e.Message)
	a.want(`,"settled":`)
	a.yes()
	if a.see(`,"maybe_done":`) { // or nobody knows
		maybe := a.yes()
		e.MaybeDone = &maybe
	}
	if a.see(`,"position":{`) {
		for _, name := range []string{`"start":`, `,"end":`, `,"line":`, `,"column":`} {
			a.want(name)
			a.first = true
			a.int()
		}
		a.want("}")
	}
	if a.see(`,"details":`) {
		a.library('{', new(json.RawMessage))
	}
	a.last("}}")
	switch {
	case a.err != nil:
		return a.err
	case e.MaybeDone == nil || *e.MaybeDone:
		return fmt.Errorf("%w: %w", errUnknown, &e)
	}
	return &e
}

func (a *answer) yes() bool {
	if a.see("true") {
		return true
	}
	a.want("false")
	return false
}

// library has Go's own library read one value that starts with this byte. A message can have anything in it.
func (a *answer) library(start byte, into any) {
	if a.err != nil || a.at == len(a.b) || a.b[a.at] != start {
		a.fail("there's no " + string(start))
		return
	}
	d := json.NewDecoder(bytes.NewReader(a.b[a.at:]))
	if err := d.Decode(into); err != nil {
		a.fail(err.Error())
	}
	a.at += int(d.InputOffset())
}

// ------------------------------------------------------------ IDs

const idLength = 36

// idOf makes the same ID as hemolithID, without going through Go's formatting.
func idOf(n int64) (id [16]byte) {
	x := uint64(n) + 0x9e3779b97f4a7c15
	x = (x ^ x>>30) * 0xbf58476d1ce4e5b9
	x = (x ^ x>>27) * 0x94d049bb133111eb
	x ^= x >> 31
	binary.BigEndian.PutUint64(id[:], uint64(firstMoment+n)<<16|0x7000|x>>52)
	binary.BigEndian.PutUint64(id[8:], (0x8000|x>>38&0x3fff)<<48|(x*0xd6e8feb86659fd93)>>16)
	return id
}

const hexDigits = "0123456789abcdef"

// hexValue has the value of each of those digits, and 0xff for any other byte.
var hexValue = func() (t [256]byte) {
	for i := range t {
		t[i] = 0xff
	}
	for i, c := range []byte(hexDigits) {
		t[c] = byte(i)
	}
	return t
}()

// dashBefore says whether a dash comes before this byte of an ID.
func dashBefore(i int) bool { return i == 4 || i == 6 || i == 8 || i == 10 }

func appendID(to []byte, n int64) []byte {
	for i, x := range idOf(n) {
		if dashBefore(i) {
			to = append(to, '-')
		}
		to = append(to, hexDigits[x>>4], hexDigits[x&15])
	}
	return to
}

// readID says whether these are the 36 bytes of one of our IDs. All of an ID follows from its number, so one wrong digit is enough.
func readID(s []byte) (n int64, ours bool) {
	var id [16]byte
	at := 0
	for i := range id {
		if dashBefore(i) {
			if s[at] != '-' {
				return 0, false
			}
			at++
		}
		high, low := hexValue[s[at]], hexValue[s[at+1]]
		if high|low > 15 {
			return 0, false
		}
		id[i] = high<<4 | low
		at += 2
	}
	n = int64(binary.BigEndian.Uint64(id[:])>>16) - firstMoment
	return n, idOf(n) == id
}

// ------------------------------------------------------------ one connection

// handQuestion is what's the same each time.
type handQuestion struct {
	start []byte // of the request's body, with the text in it
	front string // of the answer
}

type byHand struct {
	db        *hemolithDB
	dial      func(context.Context) (net.Conn, error)
	questions map[string]*handQuestion
	head      []byte // of every request, up to its own name
	name      []byte // of the last request, which its answer has to have too
	asks      int64  // how many there were

	conn net.Conn  // none before the first request, or after anything went wrong. If its last answer wasn't one, the next request makes a new one
	used time.Time // when its last answer came
	ctx  context.Context
	calm func() // stops watching ctx

	asked      *handQuestion
	body, out  []byte
	parameters int
	cannot     error // why this request can't be sent
	in         []byte
	from, to   int    // what has come and wasn't read yet is in[from:to]
	whole      []byte // a body that came in pieces
	answer     answer
}

func newByHand(d *hemolithDB) *byHand {
	c := &byHand{db: d, questions: map[string]*handQuestion{}, in: make([]byte, 64<<10), calm: func() {},
		head: []byte("POST /query HTTP/1.1\r\nHost: 127.0.0.1:" + hemolithPort + "\r\nAuthorization: " + d.login + "\r\nContent-Type: application/json\r\n" + requestName + ": ")}
	c.name = []byte(rand.Text() + "-") // nobody else's names start like this
	c.dial = func(ctx context.Context) (net.Conn, error) {
		return (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, "tcp", "127.0.0.1:"+hemolithPort)
	}
	names := []string{"place_order_1", "place_order_2", "place_order_3", "place_order_4", "place_order_5"}
	for name := range columnsOf {
		if name != "place_order" {
			names = append(names, name)
		}
	}
	for _, name := range names {
		text, err := json.Marshal(d.queries[name])
		if err != nil || d.queries[name] == "" {
			panic("there's no text for " + name)
		}
		c.questions[name] = &handQuestion{[]byte(`{"database":"` + hemolithDatabase + `","query":` + string(text)), frontOf(name)}
	}
	return c
}

func (c *byHand) begin(name string) {
	c.asked = c.questions[name]
	c.body, c.parameters, c.cannot = append(c.body[:0], c.asked.start...), 0, nil
}

func (c *byHand) parameter(name string) {
	if c.parameters++; c.parameters == 1 {
		c.body = append(c.body, `,"parameters":{"`...)
	} else {
		c.body = append(c.body, `,"`...)
	}
	c.body = append(append(c.body, name...), `":`...)
}

func (c *byHand) putID(name string, n int64) {
	c.parameter(name)
	c.body = append(appendID(append(c.body, '"'), n), '"')
}

func (c *byHand) putInt(name string, n int64) {
	c.parameter(name)
	c.body = strconv.AppendInt(c.body, n, 10)
}

func (c *byHand) putText(name, s string) {
	c.parameter(name)
	if strings.ContainsFunc(s, func(r rune) bool { return r < ' ' || r == '"' || r == '\\' || r == utf8.RuneError }) {
		c.cannot = fmt.Errorf("the client by hand can only send plain text, and not %q", s)
	}
	c.body = append(append(append(c.body, '"'), s...), '"')
}

// idleFor is how long a connection may have had nothing to do. The server closes one after a minute, and a request that's sent just then gets no answer.
const idleFor = 5 * time.Second

const nameStart = 26 + 1 // how long the part of a request's name is that's always the same

// ask sends the request, and gives its answer from the first row on. If a write was sent and no good answer came, the error is errUnknown.
func (c *byHand) ask(ctx context.Context) (*answer, error) {
	if c.cannot != nil {
		return nil, c.cannot
	}
	if c.parameters > 0 {
		c.body = append(c.body, '}')
	}
	c.body = append(c.body, '}')
	if err := ctx.Err(); err != nil {
		return nil, fmt.Errorf("nothing was sent: %w", err)
	}
	if c.conn != nil && (time.Since(c.used) > idleFor || c.answer.err != nil) { // or its last answer wasn't one
		c.Close()
	}
	c.answer = answer{}
	if c.conn == nil {
		conn, err := c.dial(ctx)
		if err != nil {
			return nil, fmt.Errorf("nothing was sent: %w", err)
		}
		c.conn, c.from, c.to = conn, 0, 0
	}
	c.watch(ctx)
	c.asks++
	c.name = strconv.AppendInt(c.name[:nameStart], c.asks, 10)
	c.out = append(append(append(c.out[:0], c.head...), c.name...), "\r\nContent-Length: "...)
	c.out = append(append(strconv.AppendInt(c.out, int64(len(c.body)), 10), "\r\n\r\n"...), c.body...)
	if _, err := c.conn.Write(c.out); err != nil {
		c.Close()
		return nil, fmt.Errorf("%w: %w", errUnknown, err)
	}
	status, body, stays, err := c.receive()
	c.used = time.Now()
	if err != nil || !stays {
		c.Close()
	}
	if err != nil {
		return nil, err
	}
	if status != http.StatusOK {
		if err = refusal(status, body); errors.Is(err, errBadAnswer) {
			c.Close()
		}
		return nil, err
	}
	c.answer.b = body
	c.answer.want(c.asked.front)
	return &c.answer, c.answer.err
}

// watch makes sure that a request ends when its context does. Most requests share theirs with the ones before, so there's rarely anything to do.
func (c *byHand) watch(ctx context.Context) {
	if ctx == c.ctx {
		return
	}
	c.stopWatching()
	conn, done := c.conn, make(chan struct{})
	stop := context.AfterFunc(ctx, func() {
		conn.SetDeadline(time.Unix(1, 0)) // a moment that has passed, so nothing waits any longer
		close(done)
	})
	c.ctx, c.calm = ctx, func() {
		if !stop() { // it has happened, or it's just happening
			<-done
			conn.SetDeadline(time.Time{})
		}
	}
}

func (c *byHand) stopWatching() {
	c.calm()
	c.ctx, c.calm = nil, func() {}
}

func (c *byHand) Close() error {
	c.stopWatching()
	if c.conn != nil {
		c.conn.Close()
		c.conn = nil
	}
	return nil
}

// need waits until this many bytes are there.
func (c *byHand) need(n int) error {
	for c.to-c.from < n {
		if c.from+n > len(c.in) {
			into := c.in
			if n > len(c.in) {
				into = make([]byte, max(n, 2*len(c.in)))
			}
			c.to = copy(into, c.in[c.from:c.to])
			c.in, c.from = into, 0
		}
		got, err := c.conn.Read(c.in[c.to:])
		if c.to += got; err != nil && c.to-c.from < n {
			if err == io.EOF {
				err = io.ErrUnexpectedEOF
			}
			return fmt.Errorf("%w: after %d bytes: %w", errUnknown, c.to-c.from, err)
		}
	}
	return nil
}

// upTo gives everything before the next `mark`, and goes past it. It's an error if that's more than `most`.
func (c *byHand) upTo(mark string, most int) ([]byte, error) {
	for seen := 0; ; {
		i := bytes.Index(c.in[c.from+seen:c.to], []byte(mark))
		if i >= 0 && seen+i <= most {
			b := c.in[c.from : c.from+seen+i]
			c.from += seen + i + len(mark)
			return b, nil
		}
		if i >= 0 || c.to-c.from >= most+len(mark) {
			return nil, notExpected("there's no end to %.100q", c.in[c.from:c.to])
		}
		seen = max(0, c.to-c.from-len(mark)+1)
		if err := c.need(c.to - c.from + 1); err != nil {
			return nil, err
		}
	}
}

const longestAnswer = 1 << 30

// receive reads one HTTP answer. stays says whether the connection can be used again. The body is only good until the next one.
func (c *byHand) receive() (status int, body []byte, stays bool, err error) {
	head, err := c.upTo("\r\n\r\n", 16<<10)
	if err != nil {
		return 0, nil, false, err
	}
	first, rest, _ := bytes.Cut(head, []byte("\r\n"))
	if len(first) < 13 || string(first[:9]) != "HTTP/1.1 " || first[12] != ' ' || !isPlain(first) {
		return 0, nil, false, notExpected("it starts with %.60q", first)
	}
	status = digits(first[9:12])
	length, chunked, isJSON, ours := -1, false, false, false
	stays = true
	for len(rest) > 0 {
		var line []byte
		line, rest, _ = bytes.Cut(rest, []byte("\r\n"))
		name, value, understood := bytes.Cut(line, []byte(":"))
		value = bytes.TrimSpace(value)
		switch {
		case !isName(name) || !isPlain(line): // not every program would read such a line in the same way
			understood = false
		case bytes.EqualFold(name, []byte("Content-Length")):
			understood = length < 0
			length = digits(value)
			understood = understood && length >= 0
		case bytes.EqualFold(name, []byte("Transfer-Encoding")):
			understood = !chunked && string(value) == "chunked"
			chunked = true
		case bytes.EqualFold(name, []byte("Content-Type")):
			understood = !isJSON && string(value) == "application/json"
			isJSON = true
		case bytes.EqualFold(name, []byte(requestName)):
			understood = !ours
			ours = bytes.Equal(value, c.name)
		case bytes.EqualFold(name, []byte("Content-Encoding")):
			understood = false
		case bytes.EqualFold(name, []byte("Connection")):
			stays = false // keeping it open is usual in HTTP/1.1, so nobody has to say so
		}
		if !understood {
			return 0, nil, false, notExpected("it has the header %.100q", line)
		}
	}
	switch {
	case !ours: // so it settles nothing. It may be a late answer to another request
		return 0, nil, false, fmt.Errorf("%w: the answer has another request's name, or none", errUnknown)
	case !isJSON || chunked == (length >= 0):
		return 0, nil, false, notExpected("nothing says that it's JSON, or how long it is: %.300q", head)
	case chunked:
		body, err = c.chunks()
	default:
		if err = c.need(length); err == nil {
			body = c.in[c.from : c.from+length]
			c.from += length
		}
	}
	if err == nil && c.from != c.to {
		err = notExpected("%d bytes came after the end", c.to-c.from)
	}
	return status, body, stays, err
}

// isName says whether this can be the name of a header. HTTP allows a few more signs, which nobody uses.
func isName(s []byte) bool {
	for _, x := range s {
		if letter := x | 0x20; (letter < 'a' || letter > 'z') && (x < '0' || x > '9') && x != '-' {
			return false
		}
	}
	return len(s) > 0
}

// isPlain says whether there are only ordinary signs in this, and not half of a line break, for example, or a space that isn't an ordinary one.
func isPlain(s []byte) bool {
	for _, x := range s {
		if x < ' ' || x > '~' {
			return false
		}
	}
	return true
}

// chunks reads a body that comes in pieces, each with its length in front. The last one is empty.
func (c *byHand) chunks() ([]byte, error) {
	for c.whole = c.whole[:0]; ; {
		size, err := c.upTo("\r\n", 16)
		if err != nil {
			return nil, err
		}
		n, bad := strconv.ParseUint(string(size), 16, 31)
		if bad != nil || len(c.whole)+int(n) > longestAnswer {
			return nil, notExpected("a piece has the length %q", size)
		}
		if err := c.need(int(n) + 2); err != nil {
			return nil, err
		}
		piece := c.in[c.from : c.from+int(n)+2]
		c.from += len(piece)
		if string(piece[n:]) != "\r\n" {
			return nil, notExpected("a piece is longer than its length, %d", n)
		}
		if n == 0 {
			return c.whole, nil
		}
		c.whole = append(c.whole, piece[:n]...)
	}
}

// digits reads a number that has only digits in it, or gives -1.
func digits(s []byte) int {
	n := 0
	for _, x := range s {
		if x < '0' || x > '9' {
			return -1
		}
		if n = n*10 + int(x-'0'); n > longestAnswer {
			return -1
		}
	}
	if len(s) == 0 {
		return -1
	}
	return n
}

// ------------------------------------------------------------ the questions

func (c *byHand) OrderByID(ctx context.Context, id int64) (Order, bool, error) {
	c.begin("order_by_id")
	c.putID("id", id)
	a, err := c.ask(ctx)
	if err != nil {
		return Order{}, false, err
	}
	o := Order{ID: id}
	found := a.only(func() {
		o.Customer, o.PlacedAt, o.Status, o.Total, o.Note = a.id(), a.int(), a.text(), a.int(), a.text()
	})
	if err := a.nothingChanged(); err != nil {
		return Order{}, false, err
	}
	return o, found, nil
}

func (c *byHand) CustomerByEmail(ctx context.Context, email string) (Customer, bool, error) {
	c.begin("customer_by_email")
	c.putText("email", email)
	a, err := c.ask(ctx)
	if err != nil {
		return Customer{}, false, err
	}
	u := Customer{Email: email}
	found := a.only(func() { u.ID, u.Name, u.City, u.Joined, u.Note = a.id(), a.text(), a.text(), a.int(), a.text() })
	if err := a.nothingChanged(); err != nil {
		return Customer{}, false, err
	}
	return u, found, nil
}

func (c *byHand) CustomerOrders(ctx context.Context, id int64) (CustomerOrders, bool, error) {
	c.begin("customer_orders")
	c.putID("id", id)
	a, err := c.ask(ctx)
	if err != nil {
		return CustomerOrders{}, false, err
	}
	var out CustomerOrders
	found := a.only(func() {
		out.Name = a.text()
		for a.list(); a.item(); {
			out.Orders = append(out.Orders, OrderBrief{a.id(), a.int(), a.text(), a.int()})
		}
	})
	if err := a.nothingChanged(); err != nil {
		return CustomerOrders{}, false, err
	}
	return out, found, nil
}

func (c *byHand) ProductsByCategory(ctx context.Context) ([]Category, error) {
	c.begin("products_by_category")
	a, err := c.ask(ctx)
	if err != nil {
		return nil, err
	}
	out := []Category{}
	for a.row() {
		out = append(out, Category{a.text(), a.int(), a.int(), a.int(), a.int()})
	}
	if err := a.nothingChanged(); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *byHand) FriendsOfFriends(ctx context.Context, person int64) ([]Suggestion, error) {
	c.begin("friends_of_friends")
	c.putID("id", person)
	a, err := c.ask(ctx)
	if err != nil {
		return nil, err
	}
	var out []Suggestion
	for a.row() {
		out = append(out, Suggestion{a.id(), a.int()})
	}
	if err := a.nothingChanged(); err != nil {
		return nil, err
	}
	return out, nil
}

func (c *byHand) Reachable3(ctx context.Context, person int64) (int64, error) {
	c.begin("reachable_3")
	c.putID("id", person)
	a, err := c.ask(ctx)
	if err != nil {
		return 0, err
	}
	var n int64
	if !a.only(func() { n = a.int() }) {
		a.fail("there's no row with the count in it")
	}
	if err := a.nothingChanged(); err != nil {
		return 0, err
	}
	return n, nil
}

func (c *byHand) ShortestRoute(ctx context.Context, from, to int64) ([]int64, error) {
	c.begin("shortest_route")
	c.putID("from", from)
	c.putID("to", to)
	a, err := c.ask(ctx)
	if err != nil {
		return nil, err
	}
	var route []int64
	a.only(func() {
		a.list()
		a.first = true
		for len(route) == 0 || !a.see("]") && a.err == nil { // a route has at least one person in it
			route = append(route, a.id())
		}
	})
	if err := a.nothingChanged(); err != nil {
		return nil, err
	}
	return route, nil
}

func (c *byHand) FilteredRoute(ctx context.Context, from, to, since int64) ([]int64, error) {
	return c.db.client().FilteredRoute(ctx, from, to, since) // it only says why not
}

func (c *byHand) FriendFeed(ctx context.Context, person int64) ([]FeedItem, error) {
	if c.db.cfg.Options["feed"] == "client" {
		return nil, errors.New("the client by hand only asks for this in one request")
	}
	c.begin("friend_feed")
	c.putID("id", person)
	a, err := c.ask(ctx)
	if err != nil {
		return nil, err
	}
	var out []FeedItem
	for a.row() {
		out = append(out, FeedItem{a.id(), a.int(), a.id(), a.text(), a.text(), a.int()})
	}
	if err := a.nothingChanged(); err != nil {
		return nil, err
	}
	return out, nil
}

// ------------------------------------------------------------ the writes

// wrote reads an answer without rows. It says how many rows were changed, which has to be one of these.
func (c *byHand) wrote(ctx context.Context, may ...int64) (int64, error) {
	a, err := c.ask(ctx)
	if err != nil {
		return 0, err
	}
	changed, err := a.endAfter(`"changed":`)
	if err == nil && !slices.Contains(may, changed) {
		a.fail("it changed another number of rows")
		err = a.err
	}
	return changed, err
}

func (c *byHand) InsertOrder(ctx context.Context, o Order) error {
	c.begin("insert_order")
	c.putOrder(o)
	c.putInt("total", o.Total)
	_, err := c.wrote(ctx, 1)
	switch {
	case refusedWith(err, "missing_row"):
		return errNoCustomer
	case refusedWith(err, "id_taken"):
		return errIDTaken
	}
	return err
}

func (c *byHand) putOrder(o Order) {
	c.putID("id", o.ID)
	c.putID("customer", o.Customer)
	c.putInt("placed_at", o.PlacedAt)
	c.putText("status", o.Status)
	c.putText("note", o.Note)
}

func (c *byHand) PlaceOrder(ctx context.Context, o Order, items []Item) (int64, bool, error) {
	c.begin([]string{"", "place_order_1", "place_order_2", "place_order_3", "place_order_4", "place_order_5"}[len(items)])
	c.putOrder(o)
	for i, it := range items {
		c.putID([]string{"p1", "p2", "p3", "p4", "p5"}[i], it.Product)
		c.putInt([]string{"q1", "q2", "q3", "q4", "q5"}[i], it.Quantity)
	}
	a, err := c.ask(ctx)
	switch {
	case refusedWith(err, "not_one"):
		return 0, false, nil
	case refusedWith(err, "missing_row"):
		return 0, false, errNoCustomer
	case err != nil:
		return 0, false, err
	}
	var total int64
	if !a.only(func() { total = a.int() }) {
		a.fail("there's no row with the total in it")
	}
	changed, err := a.end()
	if want := int64(2*len(items) + 1); err == nil && changed != want { // each product, each line, and the order
		a.fail("it changed another number of rows")
		err = a.err
	}
	if err != nil {
		return 0, false, err
	}
	return total, true, nil
}

func (c *byHand) UpdateOrder(ctx context.Context, id int64, status string) (bool, error) {
	c.begin("update_order")
	c.putID("id", id)
	c.putText("status", status)
	changed, err := c.wrote(ctx, 0, 1)
	return changed == 1 && err == nil, err
}

func (c *byHand) DeleteOrder(ctx context.Context, id int64) (bool, error) {
	c.begin("delete_order")
	c.putID("id", id)
	changed, err := c.wrote(ctx, 0, 1)
	return changed == 1 && err == nil, err
}

// loseLines is a mistake that plant.go makes on purpose, and how it's asked doesn't matter.
func (c *byHand) loseLines(ctx context.Context, order int64) error {
	other := c.db.client()
	defer other.Close()
	return other.loseLines(ctx, order)
}
