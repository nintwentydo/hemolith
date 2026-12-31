package main

import (
	"fmt"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
)

// Stop is a stretch in which no client got an answer, though they were all waiting for one. A speed hides these, because it's an average.
type Stop struct {
	Began   string  `json:"began"`
	Seconds float64 `json:"seconds"`
	// The whole disk meanwhile, so other programs count too. They're missing if it was over before we could look twice.
	Disk *DiskUse `json:"disk,omitempty"`
}

type DiskUse struct {
	Busy        float64 `json:"busy"` // the share of the time that it had something to do
	ReadPerSec  float64 `json:"read_bytes_per_second"`
	WritePerSec float64 `json:"write_bytes_per_second"`
}

const (
	shortestStop = time.Second
	stopTick     = 100 * time.Millisecond // so a stop's length is out by this much at most
)

// beat is when one client last got an answer. Each has a cache line to itself, so writing it down costs a busy client next to nothing.
type beat struct {
	at atomic.Int64
	_  [56]byte
}

func (b *beat) now(t time.Time) { b.at.Store(t.UnixNano()) }

type diskCounters struct {
	at          time.Time
	read, write int64
	busy        time.Duration
}

func diskNow(disk string) (c diskCounters, ok bool) {
	for _, line := range readLines("/proc/diskstats") {
		f := strings.Fields(line)
		if len(f) > 12 && f[0]+":"+f[1] == disk {
			r, _ := strconv.ParseInt(f[5], 10, 64)
			w, _ := strconv.ParseInt(f[9], 10, 64)
			ms, _ := strconv.ParseInt(f[12], 10, 64)
			return diskCounters{time.Now(), r * 512, w * 512, time.Duration(ms) * time.Millisecond}, true
		}
	}
	return c, false
}

func (c diskCounters) until(d diskCounters) *DiskUse {
	s := d.at.Sub(c.at).Seconds()
	if s < stopTick.Seconds() {
		return nil
	}
	return &DiskUse{min(1, (d.busy-c.busy).Seconds()/s), float64(d.read-c.read) / s, float64(d.write-c.write) / s}
}

// watchForStops looks at the beats until it's told to finish, and returns every stop of a second or more. `tell` hears of each one when it's over.
func watchForStops(disk string, beats []beat, tell func(Stop)) (finish func() []Stop) {
	began := time.Now()
	newest := func() time.Time {
		last := began.UnixNano()
		for i := range beats {
			last = max(last, beats[i].at.Load())
		}
		return time.Unix(0, last)
	}
	var out []Stop
	last := began
	var from diskCounters // as it was when we noticed that it was quiet
	quiet := false
	over := func(end time.Time) {
		if long := end.Sub(last); long >= shortestStop {
			s := Stop{Began: last.UTC().Format("2006-01-02T15:04:05.0Z"), Seconds: long.Seconds()}
			if to, ok := diskNow(disk); quiet && ok {
				s.Disk = from.until(to)
			}
			out = append(out, s)
			if tell != nil {
				tell(s)
			}
		}
	}
	done, finished := make(chan struct{}), make(chan struct{})
	go func() {
		defer close(finished)
		tick := time.NewTicker(stopTick)
		defer tick.Stop()
		for {
			ended := false
			select {
			case <-done:
				ended = true
			case <-tick.C:
			}
			now := newest()
			if now.After(last) {
				over(now)
				last, quiet = now, false
			} else if !quiet {
				from, quiet = diskNow(disk)
			}
			if ended {
				over(time.Now()) // it may have ended in the middle of one
				return
			}
		}
	}()
	return func() []Stop {
		close(done)
		<-finished
		return out
	}
}

func (s Stop) String() string {
	text := fmt.Sprintf("nothing was answered for %.1f s from %s", s.Seconds, s.Began)
	if s.Disk != nil {
		text += fmt.Sprintf(". Meanwhile the disk was busy %.0f%% of the time, reading %.0f and writing %.0f MB a second",
			100*s.Disk.Busy, s.Disk.ReadPerSec/1e6, s.Disk.WritePerSec/1e6)
	}
	return text
}
