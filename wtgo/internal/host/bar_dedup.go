package host

import (
	"sync"

	"wondertrader/wtgo/pkg/cta"
)

// BarEventDecision classifies an incoming bar close relative to prior state.
type BarEventDecision uint8

const (
	BarAccept BarEventDecision = iota
	BarDuplicate
	BarLate
)

// BarDeduplicator enforces strict monotonic close-time deduplication per
// (Symbol, Period, Adjustment) series key.
type BarDeduplicator struct {
	mu         sync.Mutex
	lastClosed map[cta.SeriesKey]uint64
}

func NewBarDeduplicator() *BarDeduplicator {
	return &BarDeduplicator{
		lastClosed: make(map[cta.SeriesKey]uint64),
	}
}

// Seed records the latest already-closed bar observed during warmup (OnInit)
// so the same bar is not dispatched again as a fresh close event.
func (d *BarDeduplicator) Seed(key cta.SeriesKey, closeTime uint64) {
	if closeTime == 0 {
		return
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if prev, ok := d.lastClosed[key]; !ok || closeTime > prev {
		d.lastClosed[key] = closeTime
	}
}

// LastClosed returns the latest accepted closeTime for key, if any.
func (d *BarDeduplicator) LastClosed(key cta.SeriesKey) (uint64, bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	v, ok := d.lastClosed[key]
	return v, ok
}

// CheckAndAdvance classifies closeTime against the last accepted close for key.
// Only strictly newer bars advance state and return BarAccept.
func (d *BarDeduplicator) CheckAndAdvance(key cta.SeriesKey, closeTime uint64) BarEventDecision {
	d.mu.Lock()
	defer d.mu.Unlock()
	prev, ok := d.lastClosed[key]
	if ok {
		if closeTime == prev {
			return BarDuplicate
		}
		if closeTime < prev {
			return BarLate
		}
	}
	d.lastClosed[key] = closeTime
	return BarAccept
}
