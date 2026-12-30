package main

// The timing loop. Each client sends its next request as soon as it has the last answer.

import (
	"bufio"
	"context"
	"errors"
	"fmt"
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
	ClientLimit  int      `json:"client_cores_allowed"`
	// Requests per second in each second of warming up, before the lock was taken.
	Settling []float64 `json:"settling,omitempty"`
}

type counters struct {
	busy, stolen            float64 // seconds, over all the timing cores
	clientBusy              float64 // seconds, over the client's cores, stolen time included
	at                      time.Time
	client, server          float64 // seconds of CPU
	read, write, rops, wops int64
	diskRead, diskWrite     int64
}

type meter struct {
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
			if v, ok := strings.CutPrefix(line, "usage_usec "); ok {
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
	clients map[int][]Client
}

func (b *Bench) connect(ctx context.Context, n int) ([]Client, error) {
	if c := b.clients[n]; c != nil {
		return c, nil
	}
	out := make([]Client, n)
	errs := make([]error, n)
	var wg sync.WaitGroup
	for i := range n {
		wg.Go(func() { out[i], errs[i] = b.db.Client(ctx) })
	}
	wg.Wait()
	b.clients[n] = out
	return out, errors.Join(errs...)
}

type tally struct {
	latency                 []float32
	errors, timeouts, wrong int64
	examples                []string
	last                    time.Time
	none                    bool
}

func (t *tally) example(s string) {
	if len(t.examples) < 3 {
		t.examples = append(t.examples, s)
	}
}

// burst runs one workload with n clients for a while, and returns what each saw.
func (b *Bench) burst(ctx context.Context, workload string, n int, length time.Duration) ([]tally, time.Time, error) {
	clients, err := b.connect(ctx, n)
	if err != nil {
		return nil, time.Time{}, err
	}
	b.seed++
	limited := slowKind(workload)
	tallies := make([]tally, n)
	var wg sync.WaitGroup
	var fatal atomic.Pointer[error]
	watchdog := time.AfterFunc(length+60*time.Second, func() {
		fmt.Fprintf(os.Stderr, "%s with %d clients hung for a minute past its end\n", workload, n)
		os.Exit(3)
	})
	defer watchdog.Stop()
	start := time.Now()
	end := start.Add(length)
	for i := range n {
		wg.Go(func() {
			w := newWorker(b.work, clients[i], i, n, b.seed)
			t := &tallies[i]
			t.latency = make([]float32, 0, 1<<14)
			before := time.Now()
			for before.Before(end) {
				rctx, cancel := ctx, context.CancelFunc(nil)
				if limited {
					rctx, cancel = context.WithTimeout(ctx, b.limit)
				}
				wrong, err := w.do(rctx, workload)
				after := time.Now()
				if cancel != nil {
					if err != nil && rctx.Err() != nil {
						t.timeouts++
					}
					cancel()
				}
				switch {
				case err == nil:
					t.latency = append(t.latency, float32(after.Sub(before)))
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
	if e := fatal.Load(); e != nil {
		return nil, start, fmt.Errorf("reconnecting: %w", *e)
	}
	return tallies, start, nil
}

// settle runs a workload a second at a time until its speed stops changing, or until most.
func (b *Bench) settle(ctx context.Context, workload string, n int, most time.Duration) ([]float64, error) {
	var speeds []float64
	for began := time.Now(); time.Since(began) < most; {
		ts, start, err := b.burst(ctx, workload, n, time.Second)
		if err != nil {
			return nil, err
		}
		done, last := 0, start
		for _, t := range ts {
			done += len(t.latency)
			if t.last.After(last) {
				last = t.last
			}
			for _, e := range t.examples {
				if !strings.HasPrefix(e, "error") {
					continue // wrong answers are counted when it's measured
				}
				fmt.Fprintf(os.Stderr, "while settling %s with %d clients: %s\n", workload, n, e)
			}
			if t.none {
				return speeds, nil
			}
		}
		speeds = append(speeds, float64(done)/max(last.Sub(start).Seconds(), 1e-9))
		if k := len(speeds); k >= 5 {
			tail := speeds[k-4:]
			if lo, hi := slices.Min(tail), slices.Max(tail); hi-lo < 0.08*hi {
				break
			}
		}
	}
	return speeds, nil
}

func (b *Bench) measure(ctx context.Context, workload string, n, repeats int, warm, length time.Duration, cores int) (*Measurement, error) {
	m := &Measurement{Database: b.name, Workload: workload, Clients: n, Started: time.Now().UTC().Format(time.RFC3339), ClientLimit: cores}
	retries, refused := b.db.Retries(), b.ledger.Refused
	ts, _, err := b.burst(ctx, workload, n, warm)
	if err != nil {
		return nil, err
	}
	// Nothing here is timed, but a failure still matters. It can leave a write with an unknown outcome.
	for _, t := range ts {
		for _, e := range t.examples {
			if strings.HasPrefix(e, "error") {
				fmt.Fprintf(os.Stderr, "while warming up %s with %d clients: %s\n", workload, n, e)
			}
		}
	}
	var all []float32
	for len(m.Repeats) < repeats {
		before := b.meter.now()
		watch := watchForFreezes()
		ts, start, err := b.burst(ctx, workload, n, length)
		frozen := watch.stop()
		if err != nil {
			return nil, err
		}
		after := b.meter.now()
		last := start
		r := Repeat{Load1: load1(), FrozenSeconds: frozen}
		for _, t := range ts {
			r.Requests += int64(len(t.latency))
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
		took := after.at.Sub(before.at)
		if frozen > 0 && b.spare >= took && !m.StoppedEarly {
			b.spare -= took
			m.ThrownAway = append(m.ThrownAway, r)
			continue
		}
		for _, t := range ts {
			all = append(all, t.latency...)
		}
		m.Repeats = append(m.Repeats, r)
		m.Requests += r.Requests
		if m.StoppedEarly {
			break
		}
	}
	slices.Sort(all)
	at := func(p float64) float64 {
		if len(all) == 0 {
			return 0
		}
		i := min(len(all)-1, int(p*float64(len(all))))
		return float64(all[i]) / 1000
	}
	m.P50, m.P95, m.P99, m.Slowest = at(0.50), at(0.95), at(0.99), at(1)
	m.Retries, m.Refused = b.db.Retries()-retries, b.ledger.Refused-refused
	return m, nil
}
