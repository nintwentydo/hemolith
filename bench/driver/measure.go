package main

// The timing loop. Each client sends its next request as soon as it has the last answer.

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"hash/fnv"
	"math"
	"math/bits"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"
)

type Repeat struct {
	Requests  int64   `json:"requests"`
	Seconds   float64 `json:"seconds"`
	PerSecond float64 `json:"per_second"`
	// Cores kept busy, on average. For an embedded database it's all in the client figure.
	ClientCores float64 `json:"client_cores"`
	ServerCores float64 `json:"server_cores"`
	// What the database's container read and wrote.
	ReadBytes  int64 `json:"read_bytes"`
	WriteBytes int64 `json:"write_bytes"`
	ReadOps    int64 `json:"read_ops"`
	WriteOps   int64 `json:"write_ops"`
	// What everything else did to the same disk meanwhile.
	OtherReadBytes  int64   `json:"other_read_bytes"`
	OtherWriteBytes int64   `json:"other_write_bytes"`
	Load1           float64 `json:"load_1min"`
	// Cores' worth of time that other programs, and the machine underneath this virtual one, took from the timing cores.
	OtherCores  float64 `json:"other_cores"`
	StolenCores float64 `json:"stolen_cores"`
	// How busy the client's own cores were, whoever used them. Zero for a database that shares the client's cores.
	ClientCoresBusy float64 `json:"client_cores_busy"`
	// How long the whole machine froze, counting only gaps over a quarter of a second.
	FrozenSeconds float64 `json:"frozen_seconds"`
}

type Measurement struct {
	Database string   `json:"database"`
	Workload string   `json:"workload"`
	Clients  int      `json:"clients"`
	Started  string   `json:"started"`
	Repeats  []Repeat `json:"repeats"`
	// Repeats during which the whole machine froze. They were run again, and don't count towards anything below.
	ThrownAway   []Repeat `json:"thrown_away,omitempty"`
	Requests     int64    `json:"requests"`
	P50          float64  `json:"p50_us"`
	P95          float64  `json:"p95_us"`
	P99          float64  `json:"p99_us"`
	Slowest      float64  `json:"slowest_us"`
	Errors       int64    `json:"errors"`
	Timeouts     int64    `json:"timeouts"`
	Retries      int64    `json:"retries"`
	Refused      int64    `json:"refused"`
	Wrong        int64    `json:"wrong"`
	Examples     []string `json:"examples,omitempty"`
	StoppedEarly bool     `json:"stopped_early,omitempty"`
	// How many orders there were when the timing of a workload that writes began. How far a database got while it warmed up makes a difference to it.
	Orders int64 `json:"orders,omitempty"`
	// For one that deletes orders: how many it could still have deleted when its timing ended, and how many it had before it warmed up.
	ToDelete []int64 `json:"to_delete,omitempty"`
	// When no client got an answer for a second or more, in the repeats that count and while settling. An empty list says that we looked.
	Stops         []Stop `json:"stops"`
	SettlingStops []Stop `json:"settling_stops,omitempty"`
	ClientLimit   int    `json:"client_cores_allowed"`
	PoolBytes     int64  `json:"client_pool_bytes"` // the client's own memory, before it asked anything
	// Warming up, before the lock was taken, and the short while just before the timing.
	Settling []Stretch `json:"settling"`
	Warming  Warming   `json:"warming"`
	// One small write and flush on this disk, just before a workload that writes was timed.
	Flush *Flush `json:"flush_us,omitempty"`
}

// Warming is how the requests went that weren't timed. A database that fails or gets something wrong there isn't clean when it's timed.
type Warming struct {
	Requests int64    `json:"requests"` // the ones with an answer
	Errors   int64    `json:"errors"`
	Timeouts int64    `json:"timeouts"`
	Wrong    int64    `json:"wrong"`
	Examples []string `json:"examples,omitempty"`
}

func (w *Warming) merge(o Warming) {
	w.Requests, w.Errors, w.Timeouts, w.Wrong = w.Requests+o.Requests, w.Errors+o.Errors, w.Timeouts+o.Timeouts, w.Wrong+o.Wrong
	w.Examples = append(w.Examples, o.Examples[:min(len(o.Examples), max(0, 5-len(w.Examples)))]...)
}

func (w *Warming) add(what string, ts []tally) {
	for _, t := range ts {
		for _, e := range t.examples { // if the rest goes wrong, there's no file to find them in
			fmt.Fprintf(os.Stderr, "while warming up, %s: %s\n", what, e)
		}
		w.merge(Warming{t.took.total, t.errors, t.timeouts, t.wrong, t.examples})
	}
}

type counters struct {
	busy, stolen            float64 // seconds, over all the timing cores
	clientBusy              float64 // seconds, over the client's cores, stolen time included
	at                      time.Time
	client, server          float64 // seconds of CPU
	read, write, rops, wops int64
	diskRead, diskWrite     int64
}

type Flush struct {
	P50 float64 `json:"p50"`
	P95 float64 `json:"p95"`
}

// flushTime is how long one 4 KB write and flush takes in this folder. The disk is shared, and its speed changes from one minute to the next.
func flushTime(folder string) (*Flush, error) {
	f, err := os.CreateTemp(folder, "flush-")
	if err != nil {
		return nil, err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	const n = 100
	if _, err := f.Write(make([]byte, n*4096)); err != nil {
		return nil, err
	}
	if err := f.Sync(); err != nil {
		return nil, err
	}
	page, took := []byte(strings.Repeat("x", 4096)), make([]float64, n)
	for i := range took {
		start := time.Now()
		if _, err := f.WriteAt(page, int64(i)*4096); err != nil {
			return nil, err
		}
		if err := syscall.Fdatasync(int(f.Fd())); err != nil {
			return nil, err
		}
		took[i] = math.Round(float64(time.Since(start).Nanoseconds()) / 1000)
	}
	slices.Sort(took)
	return &Flush{took[n/2], took[n*95/100]}, nil
}

type meter struct {
	embedded     bool // the database runs inside this program, so its cgroup holds the client as well
	cgroup, disk string
	cores        map[string]bool // the timing cores, as "cpu24"
	clientCores  map[string]bool // the ones that are only for the client
}

func (m meter) now() counters {
	c := counters{at: time.Now()}
	var ru syscall.Rusage
	if syscall.Getrusage(syscall.RUSAGE_SELF, &ru) == nil {
		c.client = float64(ru.Utime.Nano()+ru.Stime.Nano()) / 1e9
	}
	if m.cgroup != "" {
		for _, line := range readLines(filepath.Join(m.cgroup, "cpu.stat")) {
			if v, ok := strings.CutPrefix(line, "usage_usec "); ok && !m.embedded {
				n, _ := strconv.ParseFloat(v, 64)
				c.server = n / 1e6
			}
		}
		for _, line := range readLines(filepath.Join(m.cgroup, "io.stat")) {
			f := strings.Fields(line)
			if len(f) == 0 || f[0] != m.disk {
				continue
			}
			for _, kv := range f[1:] {
				k, v, _ := strings.Cut(kv, "=")
				n, _ := strconv.ParseInt(v, 10, 64)
				switch k {
				case "rbytes":
					c.read = n
				case "wbytes":
					c.write = n
				case "rios":
					c.rops = n
				case "wios":
					c.wops = n
				}
			}
		}
	}
	for _, line := range readLines("/proc/stat") {
		f := strings.Fields(line)
		if len(f) < 9 || !m.cores[f[0]] {
			continue
		}
		for i, v := range f[1:9] { // user nice system idle iowait irq softirq steal, in hundredths of a second
			n, _ := strconv.ParseFloat(v, 64)
			if i != 3 && i != 4 && m.clientCores[f[0]] {
				c.clientBusy += n / 100
			}
			switch i {
			case 3, 4:
			case 7:
				c.stolen += n / 100
			default:
				c.busy += n / 100
			}
		}
	}
	for _, line := range readLines("/proc/diskstats") {
		f := strings.Fields(line)
		if len(f) > 9 && f[0]+":"+f[1] == m.disk {
			r, _ := strconv.ParseInt(f[5], 10, 64)
			w, _ := strconv.ParseInt(f[9], 10, 64)
			c.diskRead, c.diskWrite = r*512, w*512
		}
	}
	return c
}

// freezes watches for moments when nothing on the machine runs, not even a thread that only sleeps.
type freezes struct {
	total atomic.Int64
	done  atomic.Bool
}

func watchForFreezes() *freezes {
	f := &freezes{}
	go func() {
		runtime.LockOSThread()
		nap := syscall.NsecToTimespec(int64(5 * time.Millisecond))
		for last := time.Now(); !f.done.Load(); {
			syscall.Nanosleep(&nap, nil)
			now := time.Now()
			if gap := now.Sub(last); gap > 250*time.Millisecond {
				f.total.Add(int64(gap))
			}
			last = now
		}
	}()
	return f
}

func (f *freezes) stop() float64 {
	f.done.Store(true)
	return time.Duration(f.total.Load()).Seconds()
}

func readLines(path string) (out []string) {
	f, err := os.Open(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	for s := bufio.NewScanner(f); s.Scan(); {
		out = append(out, s.Text())
	}
	return out
}

func load1() float64 {
	l := readLines("/proc/loadavg")
	if len(l) == 0 {
		return 0
	}
	v, _ := strconv.ParseFloat(strings.Fields(l[0])[0], 64)
	return v
}

// Bench runs workloads against one open database.
type Bench struct {
	name    string
	db      DB
	work    *Work
	meter   meter
	limit   time.Duration // the longest one slow request may take
	spare   time.Duration // how much longer than planned we may take, to run frozen repeats again
	seed    uint64
	ledger  Ledger
	mu      sync.Mutex
	clients []Client // as many as any measurement needs. The smaller ones use the first few
}

func (b *Bench) connect(ctx context.Context, n int) ([]Client, error) {
	if have := len(b.clients); have < n {
		more := make([]Client, n-have)
		errs := make([]error, len(more))
		var wg sync.WaitGroup
		for i := range more {
			wg.Go(func() { more[i], errs[i] = b.db.Client(ctx) })
		}
		wg.Wait()
		if err := errors.Join(errs...); err != nil {
			return nil, err
		}
		b.clients = append(b.clients, more...)
	}
	return b.clients[:n], nil
}

type tally struct {
	took                    *times
	errors, timeouts, wrong int64
	examples                []string
	last                    time.Time
	none                    bool
	unanswered              bool // its last request got no answer in time
}

// seen is what one burst found out.
type seen struct {
	tallies []tally
	start   time.Time
	stops   []Stop
}

func (t *tally) example(s string) {
	if len(t.examples) < 3 {
		t.examples = append(t.examples, s)
	}
}

// Short requests have no limit of their own, so these are for all of a burst. No request that works is still waiting lateAfter its end. Then the
// runner looks at what the server is doing, and has lookFor to do it. After that the request counts as timed out.
var lateAfter, lookFor = 15 * time.Second, 15 * time.Second

// stillThere asks the server something small on another connection. If it answers, only the request that's late is in trouble.
func (b *Bench) stillThere(ctx context.Context) (said string, answers bool) {
	ctx, cancel := context.WithTimeout(ctx, lookFor)
	defer cancel()
	began := time.Now()
	if _, err := b.db.Settings(ctx); err != nil {
		return fmt.Sprintf("and another connection got no answer in %.1f s: %v", time.Since(began).Seconds(), err), false
	}
	return fmt.Sprintf("but another connection got its answer in %.3f s", time.Since(began).Seconds()), true
}

// seedFor decides what a burst draws, and depends on nothing else. So for reads, every database gets the same questions, however long it took to warm up. Writes
// are drawn in the same way too, but the ID and the time of a new order, the next status, and which order is deleted next follow from the writes before.
func (b *Bench) seedFor(workload, what string, n, number int) uint64 {
	h := fnv.New64a()
	fmt.Fprintf(h, "%d %s %s %d %d", b.seed, workload, what, n, number)
	return h.Sum64()
}

// burst runs one workload with n clients for a while, and returns what each saw, and when none of them saw anything.
func (b *Bench) burst(ctx context.Context, workload string, n int, length time.Duration, seed uint64) (*seen, error) {
	clients, err := b.connect(ctx, n)
	if err != nil {
		return nil, err
	}
	limited := slowKind(workload)
	tallies := make([]tally, n)
	var wg sync.WaitGroup
	var fatal atomic.Pointer[error]
	bctx, giveUp := context.WithCancel(ctx)
	defer giveUp()
	late := time.AfterFunc(length+lateAfter, func() {
		fmt.Printf("LATE %s with %d clients\n", workload, n)
		time.AfterFunc(lookFor, giveUp)
		said, _ := b.stillThere(ctx)
		fmt.Printf("LATE %s\n", said)
	})
	defer late.Stop()
	watchdog := time.AfterFunc(length+60*time.Second, func() {
		fmt.Fprintf(os.Stderr, "%s with %d clients hung for a minute past its end\n", workload, n)
		os.Exit(exitHung)
	})
	defer watchdog.Stop()
	beats := make([]beat, n)
	stops := watchForStops(b.meter.disk, beats, nil)
	start := time.Now()
	end := start.Add(length)
	for i := range n {
		wg.Go(func() {
			w := newWorker(b.work, clients[i], i, n, seed)
			t := &tallies[i]
			t.took = &times{}
			before := time.Now()
			for before.Before(end) {
				rctx, cancel := bctx, context.CancelFunc(nil)
				if limited {
					rctx, cancel = context.WithTimeout(bctx, b.limit)
				}
				wrong, err := w.do(rctx, workload)
				after := time.Now()
				if t.unanswered = err != nil && rctx.Err() != nil; t.unanswered {
					t.timeouts++
				}
				if cancel != nil {
					cancel()
				}
				switch {
				case err == nil:
					beats[i].now(after)
					t.took.add(after.Sub(before))
					if wrong != "" {
						t.wrong++
						t.example("wrong: " + wrong)
					}
				case errors.Is(err, errNoneLeft):
					t.none = true
				default:
					t.errors++
					t.example("error: " + err.Error())
					// The connection may be unusable now.
					w.c.Close()
					c, cerr := b.db.Client(ctx)
					if cerr != nil {
						fatal.Store(&cerr)
						return
					}
					clients[i], w.c = c, c
					after = time.Now()
				}
				t.last, before = after, after
				if t.none {
					break
				}
			}
			b.mu.Lock()
			b.ledger.merge(&w.ledger)
			b.mu.Unlock()
		})
	}
	wg.Wait()
	found := &seen{tallies, start, stops()} // before we ask anything else, or that would count as waiting too
	// A client's last request got no answer. Was that only slow, or has the server gone for good?
	if ctx.Err() == nil && slices.ContainsFunc(tallies, func(t tally) bool { return t.unanswered }) {
		said, answers := b.stillThere(ctx)
		fmt.Printf("LATE %s\n", said)
		if !answers {
			fmt.Fprintf(os.Stderr, "%s with %d clients: it didn't answer in time, and not on another connection either, so the server has stopped answering\n", workload, n)
			os.Exit(exitHung)
		}
	}
	if e := fatal.Load(); e != nil {
		return nil, fmt.Errorf("reconnecting: %w", *e)
	}
	return found, nil
}

// Stretch is a few seconds of settling, and what each request cost. Speed alone can't show whether a database is warm, because
// one that's starved by other programs looks level too. What a request costs doesn't depend on how busy the cores are.
type Stretch struct {
	Seconds   float64 `json:"seconds"`
	PerSecond float64 `json:"per_second"`
	CPU       float64 `json:"cpu_us"` // the database's processor time for each request
	Reads     float64 `json:"reads"`  // reads from the disk for each request
}

const (
	shortestStretch = 5.0  // seconds
	enoughCPU       = 20.0 // seconds of processor time, so a starved database gets longer
	longestStretch  = 20.0 // for one that mostly waits for the disk
)

// settled is what we saw while a workload warmed up.
type settled struct {
	stretches []Stretch
	stops     []Stop
	warming   Warming
}

// leaveToTime is the share of the orders that settling leaves for the timing. It's the same for every database.
var leaveToTime = map[string]float64{"delete_order": 0.75, "mixed": 0.5}

// settle runs a workload until each request costs the same as before, until most, or until there's only enough left to time.
func (b *Bench) settle(ctx context.Context, workload string, n int, most time.Duration) (*settled, error) {
	out := &settled{}
	began := time.Now()
	from, requests, seconds := b.meter.now(), int64(0), 0.0
	for number := 0; ; number++ {
		s, err := b.burst(ctx, workload, n, time.Second, b.seedFor(workload, "settling", n, number))
		if err != nil {
			return nil, err
		}
		out.stops = append(out.stops, s.stops...)
		out.warming.add(workload, s.tallies)
		last, none := s.start, false
		for _, t := range s.tallies {
			requests += t.took.total
			if t.last.After(last) {
				last = t.last
			}
			none = none || t.none
		}
		seconds += last.Sub(s.start).Seconds()
		now := b.meter.now()
		cpu := now.server - from.server
		if b.meter.embedded || b.meter.cgroup == "" { // the database is in this program, or there isn't one
			cpu = now.client - from.client
		}
		left, all := b.work.toDelete(workload)
		over := time.Since(began) >= most || none || float64(left) < leaveToTime[workload]*float64(all)
		if seconds >= shortestStretch && (cpu >= enoughCPU || seconds >= longestStretch) || over && seconds >= shortestStretch {
			each := float64(max(requests, 1))
			out.stretches = append(out.stretches, Stretch{seconds, float64(requests) / seconds, 1e6 * cpu / each, float64(now.rops-from.rops) / each})
			from, requests, seconds = now, 0, 0
		}
		if over || level(out.stretches) {
			return out, nil
		}
	}
}

// level says whether requests have stopped getting cheaper: none of the last three stretches beats the best one before them by more
// than 5%. A stretch that costs more doesn't matter, because that's other programs getting in the way, and not warming up.
func level(s []Stretch) bool {
	const recent = 3
	if len(s) <= recent {
		return false
	}
	best := func(s []Stretch, cost func(Stretch) float64) float64 {
		least := math.Inf(1)
		for _, x := range s {
			least = min(least, cost(x))
		}
		return least
	}
	cpu := func(x Stretch) float64 { return x.CPU }
	reads := func(x Stretch) float64 { return x.Reads }
	before, last := s[:len(s)-recent], s[len(s)-recent:]
	r := best(before, reads)
	return best(last, cpu) >= 0.95*best(before, cpu) && best(last, reads) >= min(0.95*r, r-0.05)
}

func (b *Bench) measure(ctx context.Context, workload string, n, repeats int, warm, length time.Duration, cores int) (*Measurement, error) {
	m := &Measurement{Database: b.name, Workload: workload, Clients: n, Started: time.Now().UTC().Format(time.RFC3339), ClientLimit: cores, Repeats: []Repeat{}, Stops: []Stop{}}
	warming, err := b.burst(ctx, workload, n, warm, b.seedFor(workload, "warming up", n, 0))
	if err != nil {
		return nil, err
	}
	m.Warming.add(workload, warming.tallies)
	if isWrite(workload) {
		m.Orders = b.work.orders + b.ledger.Orders - int64(len(b.ledger.Deleted))
	}
	all := &times{}
	for len(m.Repeats) < repeats {
		retries, refused := b.db.Retries(), b.ledger.Refused
		before := b.meter.now()
		watch := watchForFreezes()
		s, err := b.burst(ctx, workload, n, length, b.seedFor(workload, "repeat", n, len(m.Repeats)))
		frozen := watch.stop()
		if err != nil {
			return nil, err
		}
		ts, start := s.tallies, s.start
		after := b.meter.now()
		last := start
		r := Repeat{Load1: load1(), FrozenSeconds: frozen}
		for _, t := range ts {
			r.Requests += t.took.total
			if t.last.After(last) {
				last = t.last
			}
		}
		// Slow requests can finish after the end. The time until the last one finished is what they took.
		r.Seconds = last.Sub(start).Seconds()
		if r.Seconds > 0 {
			r.PerSecond = float64(r.Requests) / r.Seconds
		}
		wall := after.at.Sub(before.at).Seconds()
		r.ClientCores = (after.client - before.client) / wall
		r.ServerCores = (after.server - before.server) / wall
		r.OtherCores = max(0, (after.busy-before.busy)/wall-r.ClientCores-r.ServerCores)
		r.StolenCores = (after.stolen - before.stolen) / wall
		r.ClientCoresBusy = (after.clientBusy - before.clientBusy) / wall
		r.ReadBytes, r.WriteBytes = after.read-before.read, after.write-before.write
		r.ReadOps, r.WriteOps = after.rops-before.rops, after.wops-before.wops
		r.OtherReadBytes = max(0, after.diskRead-before.diskRead-r.ReadBytes)
		r.OtherWriteBytes = max(0, after.diskWrite-before.diskWrite-r.WriteBytes)

		// Wrong answers and failures always count, frozen or not.
		for _, t := range ts {
			m.Errors += t.errors
			m.Timeouts += t.timeouts
			m.Wrong += t.wrong
			for _, e := range t.examples {
				if len(m.Examples) < 5 {
					m.Examples = append(m.Examples, e)
				}
			}
			m.StoppedEarly = m.StoppedEarly || t.none
		}
		if m.StoppedEarly { // so this isn't a whole repeat, and says nothing about the speed
			break
		}
		took := after.at.Sub(before.at)
		// Never throw away more than we keep. A very busy database might starve the thread that watches for freezes, and then every slow
		// repeat would look frozen.
		if frozen > 0 && b.spare >= took && len(m.ThrownAway) < repeats {
			b.spare -= took
			m.ThrownAway = append(m.ThrownAway, r)
			continue
		}
		for _, t := range ts {
			all.merge(t.took)
		}
		m.Repeats, m.Stops = append(m.Repeats, r), append(m.Stops, s.stops...)
		m.Requests += r.Requests
		m.Retries += b.db.Retries() - retries
		m.Refused += b.ledger.Refused - refused
	}
	if left, had := b.work.toDelete(workload); had > 0 {
		m.ToDelete = []int64{left, had}
	}
	m.P50, m.P95, m.P99, m.Slowest = all.at(0.50), all.at(0.95), all.at(0.99), float64(all.slowest)/1000
	return m, nil
}

// times counts how long requests took, in slots less than 1% wide. It's a fixed 32 KB, however many requests there are.
// Keeping every time would take memory that an embedded database needs.
type times struct {
	slots   [64 << timeBits]uint32
	total   int64
	slowest time.Duration
}

const timeBits = 7

func timeSlot(ns uint64) int {
	if ns < 1<<timeBits {
		return int(ns)
	}
	shift := bits.Len64(ns) - 1 - timeBits
	return (shift+1)<<timeBits + int(ns>>shift) - 1<<timeBits
}

func (t *times) add(d time.Duration) {
	t.slots[timeSlot(uint64(max(d, 0)))]++
	t.total++
	t.slowest = max(t.slowest, d)
}

func (t *times) merge(o *times) {
	for i, n := range o.slots {
		t.slots[i] += n
	}
	t.total += o.total
	t.slowest = max(t.slowest, o.slowest)
}

// at returns the time, in microseconds, that this share of requests finished within.
func (t *times) at(share float64) float64 {
	rank, seen := min(t.total-1, int64(share*float64(t.total))), int64(0)
	for i, n := range t.slots {
		if seen += int64(n); n > 0 && seen > rank {
			if i < 1<<timeBits {
				return float64(i) / 1000
			}
			shift := i>>timeBits - 1
			return (float64((i&(1<<timeBits-1)+1<<timeBits)<<shift) + float64(uint64(1)<<shift)/2) / 1000 // the middle of the slot
		}
	}
	return 0
}
