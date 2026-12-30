package main

// The data generator. The same seed and size always give the same bytes.
// Each file has its own random stream, so changing one file leaves the others alone.

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"math/rand/v2"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"sync"
)

// Size says how many rows to make.
type Size struct {
	Customers, Products, Orders int
	People, Posts, Likes        int
	MeanFriends                 float64
	Islands                     int
	Ties                        bool // many orders and posts share a time, and times don't rise with IDs
}

var sizes = map[string]Size{
	// tiny is for tests only, and it's where the awkward cases live. It is never timed.
	"tiny":  {Customers: 500, Products: 60, Orders: 6_000, People: 400, Posts: 1_500, Likes: 6_000, MeanFriends: 12, Islands: 6, Ties: true},
	"small": {Customers: 100_000, Products: 10_000, Orders: 500_000, People: 20_000, Posts: 200_000, Likes: 1_000_000, MeanFriends: 46, Islands: 40},
	"large": {Customers: 2_000_000, Products: 200_000, Orders: 15_000_000, People: 1_000_000, Posts: 5_000_000, Likes: 40_000_000, MeanFriends: 57, Islands: 400},
}

const (
	dayMs      = int64(86_400_000)
	shopStart  = int64(1_577_836_800_000) // 2020-01-01
	shopEnd    = int64(1_767_225_600_000) // 2026-01-01
	maxFriends = 1000
)

// Statuses an order can have. New orders start as "new".
var statuses = []string{"new", "paid", "packed", "sent", "delivered", "returned"}

var (
	firstNames = []string{"Ada", "Bao", "Carla", "Dev", "Elif", "Finn", "Grace", "Hugo", "Ines", "Jack", "Kiri", "Liam", "Mei", "Noor", "Otis", "Priya", "Quinn", "Rosa", "Sam", "Tane", "Uma", "Viktor", "Wren", "Ximena", "Yusuf", "Zoe", "Łukasz", "Chloé", "Søren", "Nguyễn"}
	lastNames  = []string{"Abbott", "Brown", "Chen", "Diaz", "Evans", "Fraser", "Green", "Haddad", "Ito", "Jones", "Kelly", "Lopez", "Murphy", "Nolan", "O'Brien", "Patel", "Quach", "Reid", "Singh", "Taylor", "Usman", "Vella", "Walker", "Xu", "Young", "Zammit"}
	cities     = []string{"Melbourne", "Sydney", "Brisbane", "Perth", "Adelaide", "Hobart", "Darwin", "Canberra", "Auckland", "Wellington", "Suva", "Singapore", "London", "Dublin", "Toronto", "Lagos", "Lima", "Oslo", "Porto", "Kyoto"}
	words      = []string{"about", "after", "again", "bright", "carry", "clear", "coffee", "cold", "corner", "early", "evening", "field", "finally", "found", "friend", "garden", "glass", "green", "happy", "heavy", "home", "house", "just", "kitchen", "late", "letter", "light", "little", "long", "market", "morning", "music", "never", "night", "often", "open", "paper", "people", "photo", "quiet", "rain", "ready", "river", "road", "round", "small", "song", "still", "story", "street", "summer", "table", "today", "train", "under", "walk", "water", "week", "window", "winter", "work", "world", "yellow", "yesterday"}
	things     = []string{"kettle", "lamp", "chair", "mug", "rug", "shelf", "clock", "basket", "torch", "blanket", "tray", "stool", "vase", "hook", "frame", "bench"}
	kinds      = []string{"plain", "tall", "folding", "round", "heavy", "travel", "garden", "outdoor", "compact", "classic"}
)

func categoryName(i int) string { return fmt.Sprintf("category-%02d", i) }

const categories = 40

// stream returns a random source that depends only on the seed and a name.
func stream(seed uint64, name string) *rand.Rand {
	h := sha256.Sum256([]byte(fmt.Sprintf("%d/%s", seed, name)))
	var a, b uint64
	for i := 0; i < 8; i++ {
		a = a<<8 | uint64(h[i])
		b = b<<8 | uint64(h[8+i])
	}
	return rand.New(rand.NewPCG(a, b))
}

func pick(r *rand.Rand, list []string) string { return list[r.IntN(len(list))] }

// An order's note, in bytes. They're long so that the large set's orders don't fit in the 3 GB each database gets.
const shortestNote, longestNote = 200, 600

// sentence appends words until the text is between lo and hi bytes.
// Words are plain ASCII, so bytes and characters are the same.
func sentence(r *rand.Rand, out []byte, lo, hi int) []byte {
	want := lo + r.IntN(hi-lo+1)
	start := len(out)
	for len(out)-start < want {
		if len(out) > start {
			out = append(out, ' ')
		}
		out = append(out, words[r.IntN(len(words))]...)
	}
	out = out[:start+want]
	if out[len(out)-1] == ' ' {
		out[len(out)-1] = 's'
	}
	return out
}

// csvFile writes one file and works out its checksum on the way.
type csvFile struct {
	name string
	f    *os.File
	w    *bufio.Writer
	sum  interface {
		io.Writer
		Sum([]byte) []byte
	}
	rows int64
	line []byte
}

func createCSV(dir, name, header string) (*csvFile, error) {
	f, err := os.Create(filepath.Join(dir, name+".csv"))
	if err != nil {
		return nil, err
	}
	h := sha256.New()
	c := &csvFile{name: name, f: f, sum: h}
	c.w = bufio.NewWriterSize(io.MultiWriter(f, h), 1<<20)
	_, err = c.w.WriteString(header + "\n")
	return c, err
}

func (c *csvFile) num(v int64) { c.sep(); c.line = strconv.AppendInt(c.line, v, 10) }
func (c *csvFile) text(v []byte) {
	c.sep()
	c.line = append(c.line, v...)
}
func (c *csvFile) str(v string) { c.sep(); c.line = append(c.line, v...) }
func (c *csvFile) sep() {
	if len(c.line) > 0 {
		c.line = append(c.line, ',')
	}
}
func (c *csvFile) end() error {
	c.line = append(c.line, '\n')
	_, err := c.w.Write(c.line)
	c.line = c.line[:0]
	c.rows++
	return err
}

// FileInfo is what the manifest records about each file.
type FileInfo struct {
	Rows   int64  `json:"rows"`
	Bytes  int64  `json:"bytes"`
	SHA256 string `json:"sha256"`
}

func (c *csvFile) close() (FileInfo, error) {
	if err := c.w.Flush(); err != nil {
		return FileInfo{}, err
	}
	st, err := c.f.Stat()
	if err != nil {
		return FileInfo{}, err
	}
	info := FileInfo{Rows: c.rows, Bytes: st.Size(), SHA256: hex.EncodeToString(c.sum.Sum(nil))}
	return info, errors.Join(c.f.Sync(), c.f.Close())
}

// Manifest describes a generated data set.
type Manifest struct {
	Size  string              `json:"size"`
	Seed  uint64              `json:"seed"`
	Files map[string]FileInfo `json:"files"`
}

func generate(dir, sizeName string, seed uint64) error {
	size, ok := sizes[sizeName]
	if !ok {
		return fmt.Errorf("unknown size %q", sizeName)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	m := Manifest{Size: sizeName, Seed: seed, Files: map[string]FileInfo{}}
	var mu sync.Mutex
	add := func(c *csvFile) error {
		info, err := c.close()
		if err != nil {
			return err
		}
		mu.Lock()
		m.Files[c.name] = info
		mu.Unlock()
		return nil
	}

	var wg sync.WaitGroup
	errs := make([]error, 4)
	run := func(i int, f func() error) {
		wg.Add(1)
		go func() { defer wg.Done(); errs[i] = f() }()
	}
	run(0, func() error { return genCustomers(dir, size, seed, add) })
	run(1, func() error { return genProductsAndOrders(dir, size, seed, add) })
	run(2, func() error { return genPeopleAndFriends(dir, size, seed, add) })
	run(3, func() error { return genPostsAndLikes(dir, size, seed, add) })
	wg.Wait()
	if err := errors.Join(errs...); err != nil {
		return err
	}
	b, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(dir, "manifest.json"), append(b, '\n'), 0o644)
}

func genCustomers(dir string, size Size, seed uint64, add func(*csvFile) error) error {
	r := stream(seed, "customers")
	c, err := createCSV(dir, "customers", "id,email,name,city,joined,note")
	if err != nil {
		return err
	}
	buf := make([]byte, 0, 256)
	for i := 1; i <= size.Customers; i++ {
		first, last := pick(r, firstNames), pick(r, lastNames)
		c.num(int64(i))
		c.str(fmt.Sprintf("shopper%d.%04x@example.com", i, r.IntN(1<<16)))
		c.str(first + " " + last)
		c.str(pick(r, cities))
		c.num(shopStart + r.Int64N(shopEnd-shopStart))
		buf = sentence(r, buf[:0], 20, 120)
		c.text(buf)
		if err := c.end(); err != nil {
			return err
		}
	}
	return add(c)
}

func genProductsAndOrders(dir string, size Size, seed uint64, add func(*csvFile) error) error {
	r := stream(seed, "products")
	c, err := createCSV(dir, "products", "id,sku,name,category,price,stock")
	if err != nil {
		return err
	}
	prices := make([]int64, size.Products+1)
	for i := 1; i <= size.Products; i++ {
		prices[i] = 100 + r.Int64N(50_000)
		c.num(int64(i))
		c.str(fmt.Sprintf("SKU-%07d-%03d", i, r.IntN(1000)))
		c.str(pick(r, kinds) + " " + pick(r, things))
		c.str(categoryName(r.IntN(categories)))
		c.num(prices[i])
		c.num(100_000 + r.Int64N(900_000))
		if err := c.end(); err != nil {
			return err
		}
	}
	if err := add(c); err != nil {
		return err
	}

	r = stream(seed, "orders")
	orders, err := createCSV(dir, "orders", "id,customer,placed_at,status,total,note")
	if err != nil {
		return err
	}
	lines, err := createCSV(dir, "order_lines", "order,line,product,quantity,price")
	if err != nil {
		return err
	}
	step := float64(shopEnd-shopStart) / float64(size.Orders+1)
	quarters := stream(seed, "quarters")
	buf := make([]byte, 0, 256)
	for i := 1; i <= size.Orders; i++ {
		// Some customers buy far more often: squaring a random number favours low positions,
		// and the multiplication scatters those positions over the IDs.
		u := r.Float64()
		pos := int(u * u * float64(size.Customers))
		customer := scatter(pos, size.Customers) + 1
		n := 1 + r.IntN(5)
		total := int64(0)
		for l := 1; l <= n; l++ {
			product := 1 + r.IntN(size.Products)
			qty := 1 + r.Int64N(4)
			total += qty * prices[product]
			lines.num(int64(i))
			lines.num(int64(l))
			lines.num(int64(product))
			lines.num(qty)
			lines.num(prices[product])
			if err := lines.end(); err != nil {
				return err
			}
		}
		at := shopStart + int64(step*float64(i))
		at -= at % 60_000
		if size.Ties {
			at = shopStart + quarters.Int64N(24)*90*dayMs
		}
		orders.num(int64(i))
		orders.num(int64(customer))
		orders.num(at)
		orders.str(statuses[1+r.IntN(len(statuses)-1)])
		orders.num(total)
		buf = sentence(r, buf[:0], shortestNote, longestNote)
		orders.text(buf)
		if err := orders.end(); err != nil {
			return err
		}
	}
	return errors.Join(add(orders), add(lines))
}

// scatter maps 0..n-1 onto itself so that neighbours end up far apart.
func scatter(i, n int) int {
	step := int(float64(n)*0.6180339887) | 1
	for gcd(step, n) != 1 {
		step += 2
	}
	return int((uint64(i) * uint64(step)) % uint64(n))
}

func gcd(a, b int) int {
	for b != 0 {
		a, b = b, a%b
	}
	return a
}

func joinedAt(seed uint64, person int) int64 {
	// A cheap hash, so the friendship and post streams can work it out without the people file.
	x := uint64(person)*0x9E3779B97F4A7C15 ^ seed*0xBF58476D1CE4E5B9
	x ^= x >> 31
	x *= 0x94D049BB133111EB
	x ^= x >> 29
	return shopStart + int64(x%uint64((shopEnd-shopStart)/2))
}

func genPeopleAndFriends(dir string, size Size, seed uint64, add func(*csvFile) error) error {
	r := stream(seed, "people")
	c, err := createCSV(dir, "people", "id,name,city,joined")
	if err != nil {
		return err
	}
	for i := 1; i <= size.People; i++ {
		c.num(int64(i))
		c.str(pick(r, firstNames) + " " + pick(r, lastNames))
		c.str(pick(r, cities))
		c.num(joinedAt(seed, i))
		if err := c.end(); err != nil {
			return err
		}
	}
	if err := add(c); err != nil {
		return err
	}

	edges := friendships(stream(seed, "friendships"), size)
	sr := stream(seed, "since")
	f, err := createCSV(dir, "friendships", "a,b,since")
	if err != nil {
		return err
	}
	for _, e := range edges {
		a, b := int(e>>32), int(e&0xffffffff)
		from := max(joinedAt(seed, a), joinedAt(seed, b))
		f.num(int64(a))
		f.num(int64(b))
		f.num(from + sr.Int64N(shopEnd-from))
		if err := f.end(); err != nil {
			return err
		}
	}
	return add(f)
}

// friendships makes the friend graph, as sorted a<b pairs packed into one integer.
//
// Every person gets a target number of friends from a long-tailed curve. People are then lined up
// in two hidden orders, and befriend people near them in each. That's what makes friends share
// friends. The last tenth of friendships join two people at random.
func friendships(r *rand.Rand, size Size) []uint64 {
	n := size.People
	shuffled := r.Perm(n)
	islandPeople := 0
	var islands [][]int
	for i := 0; i < size.Islands; i++ {
		k := 2 + r.IntN(5)
		group := make([]int, k)
		for j := range group {
			group[j] = shuffled[islandPeople+j] + 1
		}
		islands = append(islands, group)
		islandPeople += k
	}
	lonely := n / 100
	members := shuffled[islandPeople+lonely:] // everyone else

	// Log-normal, scaled to the mean we want, and cut off at the cap.
	const sigma = 1.0
	target := make([]float64, n+1)
	for _, p := range members {
		d := math.Exp(r.NormFloat64()*sigma) / math.Exp(sigma*sigma/2) * size.MeanFriends
		target[p+1] = min(max(d, 1), maxFriends*0.97)
	}

	edges := make([]uint64, 0, int(float64(n)*size.MeanFriends/2*1.1))
	link := func(a, b int) {
		if a > b {
			a, b = b, a
		}
		edges = append(edges, uint64(a)<<32|uint64(b))
	}
	for _, share := range []float64{0.45, 0.45} {
		order := r.Perm(len(members))
		left := make([]int32, len(order))
		for i, m := range order {
			left[i] = int32(math.Round(target[members[m]+1] * share))
		}
		for i := range order {
			// Walk forward from here, skipping a few people each time, until this person has enough friends.
			// The skip grows with the number still wanted, so popular people reach further.
			gap := 1 + int(left[i])/40
			for j, tries := i, 0; left[i] > 0 && tries < 4*maxFriends; tries++ {
				j += 1 + r.IntN(2*gap)
				if j >= len(order) {
					break
				}
				if left[j] > 0 {
					left[i]--
					left[j]--
					link(members[order[i]]+1, members[order[j]]+1)
				}
			}
		}
	}
	// Random friendships: list each person once per wanted friend, shuffle, and pair them up.
	var stubs []int32
	for _, m := range members {
		k := target[m+1] * 0.10
		whole := int(k)
		if r.Float64() < k-float64(whole) {
			whole++
		}
		for j := 0; j < whole; j++ {
			stubs = append(stubs, int32(m+1))
		}
	}
	r.Shuffle(len(stubs), func(i, j int) { stubs[i], stubs[j] = stubs[j], stubs[i] })
	for i := 0; i+1 < len(stubs); i += 2 {
		if stubs[i] != stubs[i+1] {
			link(int(stubs[i]), int(stubs[i+1]))
		}
	}
	for _, g := range islands {
		for j := 1; j < len(g); j++ {
			link(g[j-1], g[j]) // a chain, so routes inside an island can be a few steps long
		}
	}
	slices.Sort(edges)
	return slices.Compact(edges)
}

func genPostsAndLikes(dir string, size Size, seed uint64, add func(*csvFile) error) error {
	r := stream(seed, "posts")
	c, err := createCSV(dir, "posts", "id,author,created_at,text")
	if err != nil {
		return err
	}
	quarters := stream(seed, "quarters")
	span := float64(shopEnd-shopStart) / 2
	start := shopStart + (shopEnd-shopStart)/2
	created := make([]int64, size.Posts+1)
	buf := make([]byte, 0, 512)
	for i := 1; i <= size.Posts; i++ {
		u := r.Float64()
		author := scatter(int(u*u*float64(size.People)), size.People) + 1
		at := start + int64(span*float64(i)/float64(size.Posts+1))
		at -= at % 60_000
		if size.Ties {
			at = start + quarters.Int64N(12)*90*dayMs
		}
		created[i] = at
		c.num(int64(i))
		c.num(int64(author))
		c.num(at)
		buf = sentence(r, buf[:0], 50, 400)
		c.text(buf)
		if err := c.end(); err != nil {
			return err
		}
	}
	if err := add(c); err != nil {
		return err
	}

	r = stream(seed, "likes")
	l, err := createCSV(dir, "likes", "person,post,at")
	if err != nil {
		return err
	}
	// Go through the posts in order and give each a long-tailed number of likes that adds up to the total.
	remaining := size.Likes
	seen := map[int]struct{}{}
	for i := 1; i <= size.Posts && remaining > 0; i++ {
		mean := float64(remaining) / float64(size.Posts-i+1)
		k := int(math.Round(r.ExpFloat64() * mean))
		k = min(k, remaining, size.People/4)
		if i == size.Posts {
			k = min(remaining, size.People/4)
		}
		clear(seen)
		for len(seen) < k {
			p := 1 + r.IntN(size.People)
			if _, dup := seen[p]; dup {
				continue
			}
			seen[p] = struct{}{}
			l.num(int64(p))
			l.num(int64(i))
			l.num(created[i] + r.Int64N(30*dayMs))
			if err := l.end(); err != nil {
				return err
			}
		}
		remaining -= k
	}
	return add(l)
}
