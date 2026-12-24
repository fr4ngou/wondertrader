package indicator

import (
	"errors"
	"fmt"
	"sync"

	"wondertrader/wtgo/internal/talibind"
	"wondertrader/wtgo/pkg/cta"
)

var (
	// ErrAlreadyFrozen is returned when registering series or binding indicators after Warmup or Freeze.
	ErrAlreadyFrozen = errors.New("indicator chain is frozen; bind indicators before warmup")
	// ErrSeriesNotBound is returned when feeding bars to an unregistered series key.
	ErrSeriesNotBound = errors.New("indicator series not registered")
	// ErrDuplicateSeries is returned when registering the same series key twice.
	ErrDuplicateSeries = errors.New("indicator series already registered")
	// ErrDuplicateIndicator is returned when binding a duplicate indicator name on the same series.
	ErrDuplicateIndicator = errors.New("duplicate indicator name on series")
	// ErrNonMonotonicBar is returned when warmup bars are out of chronological order.
	ErrNonMonotonicBar = errors.New("non-monotonic bar close times during warmup")
)

// BarStatus reports how an incoming bar event was handled by the chain.
type BarStatus uint8

const (
	StatusAccepted BarStatus = iota
	StatusDuplicate
	StatusLate
	StatusSkippedMissing
)

func (s BarStatus) String() string {
	switch s {
	case StatusAccepted:
		return "accepted"
	case StatusDuplicate:
		return "duplicate"
	case StatusLate:
		return "late"
	case StatusSkippedMissing:
		return "skipped_missing"
	default:
		return fmt.Sprintf("unknown(%d)", s)
	}
}

// MACDResult is an immutable plain-Go snapshot of a MACD calculation.
// Zero third-party types leak through this package.
type MACDResult struct {
	DIF    float64
	Signal float64
	Hist   float64
	Ready  bool
}

// BOLLResult is an immutable plain-Go snapshot of Bollinger Bands.
type BOLLResult struct {
	Upper  float64
	Middle float64
	Lower  float64
	StdDev float64
	Width  float64
	Ready  bool
}

// STOCHResult is an immutable plain-Go snapshot of Stochastic Oscillator (%K, %D).
type STOCHResult struct {
	K     float64
	D     float64
	Ready bool
}

// ADXResult is an immutable plain-Go snapshot of ADX / +DI / -DI.
type ADXResult struct {
	ADX     float64
	PlusDI  float64
	MinusDI float64
	Ready   bool
}

// KeltnerResult is an immutable plain-Go snapshot of Keltner Channels.
type KeltnerResult struct {
	Upper  float64
	Middle float64
	Lower  float64
	Ready  bool
}

// SuperTrendResult is an immutable plain-Go snapshot of SuperTrend.
type SuperTrendResult struct {
	Value     float64
	UpperBand float64
	LowerBand float64
	Direction int
	Ready     bool
}

// CustomIndicator is implemented by user-defined synchronous indicators bound via BindCustom.
type CustomIndicator interface {
	Push(bar cta.Bar) map[string]float64
	Ready() bool
}

// CustomFactory creates a fresh isolated CustomIndicator instance for a bound series.
type CustomFactory func() (CustomIndicator, error)

// CustomResult is an immutable plain-Go snapshot of a CustomIndicator.
type CustomResult struct {
	Values map[string]float64
	Ready  bool
}

// ValueSnapshot holds a scalar indicator value and its readiness flag.
type ValueSnapshot struct {
	Value float64
	Ready bool
}

// MultiValueSnapshot holds named output fields for a multi-output TA-Lib indicator (e.g. AROON, STOCHRSI).
type MultiValueSnapshot struct {
	Fields map[string]float64
	Ready  bool
}

// Snapshot is an immutable point-in-time record tying one closed bar
// to every bound indicator updated from that exact same bar.
type Snapshot struct {
	Key        cta.SeriesKey
	Bar        cta.Bar
	CloseTime  uint64
	SMA        map[string]ValueSnapshot
	EMA        map[string]ValueSnapshot
	MACD       map[string]MACDResult
	Values     map[string]ValueSnapshot
	Multi      map[string]MultiValueSnapshot
	BOLL       map[string]BOLLResult
	STOCH      map[string]STOCHResult
	ADX        map[string]ADXResult
	Keltner    map[string]KeltnerResult
	SuperTrend map[string]SuperTrendResult
	Custom     map[string]CustomResult
	AllReady   bool
}

// Ready reports whether all bound indicators have satisfied their warmup window.
func (s Snapshot) Ready() bool { return s.AllReady }

// Clone returns an isolated deep copy so callers cannot mutate shared state.
func (s Snapshot) Clone() Snapshot {
	out := s
	if len(s.SMA) > 0 {
		out.SMA = make(map[string]ValueSnapshot, len(s.SMA))
		for k, v := range s.SMA {
			out.SMA[k] = v
		}
	}
	if len(s.EMA) > 0 {
		out.EMA = make(map[string]ValueSnapshot, len(s.EMA))
		for k, v := range s.EMA {
			out.EMA[k] = v
		}
	}
	if len(s.MACD) > 0 {
		out.MACD = make(map[string]MACDResult, len(s.MACD))
		for k, v := range s.MACD {
			out.MACD[k] = v
		}
	}
	if len(s.Values) > 0 {
		out.Values = make(map[string]ValueSnapshot, len(s.Values))
		for k, v := range s.Values {
			out.Values[k] = v
		}
	}
	if len(s.Multi) > 0 {
		out.Multi = make(map[string]MultiValueSnapshot, len(s.Multi))
		for k, v := range s.Multi {
			var fields map[string]float64
			if len(v.Fields) > 0 {
				fields = make(map[string]float64, len(v.Fields))
				for fk, fv := range v.Fields {
					fields[fk] = fv
				}
			}
			out.Multi[k] = MultiValueSnapshot{Fields: fields, Ready: v.Ready}
		}
	}
	if len(s.BOLL) > 0 {
		out.BOLL = make(map[string]BOLLResult, len(s.BOLL))
		for k, v := range s.BOLL {
			out.BOLL[k] = v
		}
	}
	if len(s.STOCH) > 0 {
		out.STOCH = make(map[string]STOCHResult, len(s.STOCH))
		for k, v := range s.STOCH {
			out.STOCH[k] = v
		}
	}
	if len(s.ADX) > 0 {
		out.ADX = make(map[string]ADXResult, len(s.ADX))
		for k, v := range s.ADX {
			out.ADX[k] = v
		}
	}
	if len(s.Keltner) > 0 {
		out.Keltner = make(map[string]KeltnerResult, len(s.Keltner))
		for k, v := range s.Keltner {
			out.Keltner[k] = v
		}
	}
	if len(s.SuperTrend) > 0 {
		out.SuperTrend = make(map[string]SuperTrendResult, len(s.SuperTrend))
		for k, v := range s.SuperTrend {
			out.SuperTrend[k] = v
		}
	}
	if len(s.Custom) > 0 {
		out.Custom = make(map[string]CustomResult, len(s.Custom))
		for k, v := range s.Custom {
			var vals map[string]float64
			if len(v.Values) > 0 {
				vals = make(map[string]float64, len(v.Values))
				for fk, fv := range v.Values {
					vals[fk] = fv
				}
			}
			out.Custom[k] = CustomResult{Values: vals, Ready: v.Ready}
		}
	}
	return out
}

type seriesState struct {
	key         cta.SeriesKey
	names       map[string]struct{}
	smas        map[string]*talibind.SMA
	emas        map[string]*talibind.EMA
	macds       map[string]*talibind.MACD
	rsis        map[string]*talibind.RSI
	rmas        map[string]*talibind.RMA
	smmas       map[string]*talibind.SMMA
	stddevs     map[string]*talibind.StdDev
	ccis        map[string]*talibind.CCI
	atrs        map[string]*talibind.ATR
	atrps       map[string]*talibind.ATRP
	bolls       map[string]*talibind.BOLL
	stochs      map[string]*talibind.STOCH
	adxs        map[string]*talibind.ADX
	keltners    map[string]*talibind.Keltner
	supertrends map[string]*talibind.SuperTrend
	generics    map[string]*talibind.Generic
	customs     map[string]CustomIndicator

	hasLast   bool
	lastClose uint64
	lastSnap  Snapshot
}

func newSeriesState(key cta.SeriesKey) *seriesState {
	return &seriesState{
		key:   key,
		names: make(map[string]struct{}),
	}
}

func (st *seriesState) claimName(name string) error {
	if name == "" {
		return fmt.Errorf("indicator name must be non-empty")
	}
	if _, exists := st.names[name]; exists {
		return fmt.Errorf("%w: %q on %s", ErrDuplicateIndicator, name, st.key)
	}
	st.names[name] = struct{}{}
	return nil
}

// SeriesHandle exposes per-series indicator bindings isolated to one cta.SeriesKey.
// Bind all indicators before calling Warmup / OnBar / Freeze.
type SeriesHandle struct {
	chain *Chain
	st    *seriesState
}

// Key returns the SeriesKey bound to this handle.
func (h *SeriesHandle) Key() cta.SeriesKey { return h.st.key }

func (h *SeriesHandle) checkMutable(op, name string) error {
	if h.chain.frozen {
		return fmt.Errorf("%w: %s(%s)", ErrAlreadyFrozen, op, name)
	}
	return h.st.claimName(name)
}

func (h *SeriesHandle) BindSMA(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindSMA", name); err != nil {
		return err
	}
	ind, err := talibind.NewSMA(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.smas == nil {
		h.st.smas = make(map[string]*talibind.SMA)
	}
	h.st.smas[name] = ind
	return nil
}

func (h *SeriesHandle) BindEMA(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindEMA", name); err != nil {
		return err
	}
	ind, err := talibind.NewEMA(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.emas == nil {
		h.st.emas = make(map[string]*talibind.EMA)
	}
	h.st.emas[name] = ind
	return nil
}

func (h *SeriesHandle) BindMACD(name string, fast, slow, signal int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindMACD", name); err != nil {
		return err
	}
	ind, err := talibind.NewMACD(fast, slow, signal)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.macds == nil {
		h.st.macds = make(map[string]*talibind.MACD)
	}
	h.st.macds[name] = ind
	return nil
}

func (h *SeriesHandle) BindRSI(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindRSI", name); err != nil {
		return err
	}
	ind, err := talibind.NewRSI(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.rsis == nil {
		h.st.rsis = make(map[string]*talibind.RSI)
	}
	h.st.rsis[name] = ind
	return nil
}

func (h *SeriesHandle) BindRMA(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindRMA", name); err != nil {
		return err
	}
	ind, err := talibind.NewRMA(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.rmas == nil {
		h.st.rmas = make(map[string]*talibind.RMA)
	}
	h.st.rmas[name] = ind
	return nil
}

func (h *SeriesHandle) BindSMMA(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindSMMA", name); err != nil {
		return err
	}
	ind, err := talibind.NewSMMA(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.smmas == nil {
		h.st.smmas = make(map[string]*talibind.SMMA)
	}
	h.st.smmas[name] = ind
	return nil
}

func (h *SeriesHandle) BindStdDev(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindStdDev", name); err != nil {
		return err
	}
	ind, err := talibind.NewStdDev(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.stddevs == nil {
		h.st.stddevs = make(map[string]*talibind.StdDev)
	}
	h.st.stddevs[name] = ind
	return nil
}

func (h *SeriesHandle) BindCCI(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindCCI", name); err != nil {
		return err
	}
	ind, err := talibind.NewCCI(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.ccis == nil {
		h.st.ccis = make(map[string]*talibind.CCI)
	}
	h.st.ccis[name] = ind
	return nil
}

func (h *SeriesHandle) BindATR(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindATR", name); err != nil {
		return err
	}
	ind, err := talibind.NewATR(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.atrs == nil {
		h.st.atrs = make(map[string]*talibind.ATR)
	}
	h.st.atrs[name] = ind
	return nil
}

func (h *SeriesHandle) BindATRP(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindATRP", name); err != nil {
		return err
	}
	ind, err := talibind.NewATRP(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.atrps == nil {
		h.st.atrps = make(map[string]*talibind.ATRP)
	}
	h.st.atrps[name] = ind
	return nil
}

func (h *SeriesHandle) BindBOLL(name string, window int, k float64) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindBOLL", name); err != nil {
		return err
	}
	ind, err := talibind.NewBOLL(window, k)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.bolls == nil {
		h.st.bolls = make(map[string]*talibind.BOLL)
	}
	h.st.bolls[name] = ind
	return nil
}

func (h *SeriesHandle) BindSTOCH(name string, kWindow, dWindow int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindSTOCH", name); err != nil {
		return err
	}
	ind, err := talibind.NewSTOCH(kWindow, dWindow)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.stochs == nil {
		h.st.stochs = make(map[string]*talibind.STOCH)
	}
	h.st.stochs[name] = ind
	return nil
}

func (h *SeriesHandle) BindADX(name string, window int) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindADX", name); err != nil {
		return err
	}
	ind, err := talibind.NewADX(window)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.adxs == nil {
		h.st.adxs = make(map[string]*talibind.ADX)
	}
	h.st.adxs[name] = ind
	return nil
}

func (h *SeriesHandle) BindKeltner(name string, emaWindow, atrWindow int, multiplier float64) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindKeltner", name); err != nil {
		return err
	}
	ind, err := talibind.NewKeltner(emaWindow, atrWindow, multiplier)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.keltners == nil {
		h.st.keltners = make(map[string]*talibind.Keltner)
	}
	h.st.keltners[name] = ind
	return nil
}

func (h *SeriesHandle) BindSuperTrend(name string, atrWindow int, multiplier float64) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindSuperTrend", name); err != nil {
		return err
	}
	ind, err := talibind.NewSuperTrend(atrWindow, multiplier)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.supertrends == nil {
		h.st.supertrends = make(map[string]*talibind.SuperTrend)
	}
	h.st.supertrends[name] = ind
	return nil
}

// BindTALib binds any single-series TA-Lib 0.8.4 streaming indicator (e.g. "WMA", "DEMA", "OBV", "MFI", "SAR", "AROON").
// Single-output indicators populate Snapshot.Values[name]; multi-output indicators populate Snapshot.Multi[name].
func (h *SeriesHandle) BindTALib(name, funcName string, params map[string]any) error {
	return h.BindTALibWithPrice(name, funcName, "", params)
}

// BindTALibWithPrice is like BindTALib, allowing a price field override ("open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4")
// for single-real TA-Lib functions.
func (h *SeriesHandle) BindTALibWithPrice(name, funcName, priceField string, params map[string]any) error {
	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindTALib", name); err != nil {
		return err
	}
	ind, err := talibind.NewGeneric(funcName, priceField, params)
	if err != nil {
		delete(h.st.names, name)
		return err
	}
	if h.st.generics == nil {
		h.st.generics = make(map[string]*talibind.Generic)
	}
	h.st.generics[name] = ind
	return nil
}

func (h *SeriesHandle) BindCustom(name string, factory CustomFactory) error {
	if factory == nil {
		return fmt.Errorf("custom indicator factory must be non-nil for %q", name)
	}
	h.chain.mu.Lock()
	if h.chain.frozen {
		h.chain.mu.Unlock()
		return fmt.Errorf("%w: BindCustom(%s)", ErrAlreadyFrozen, name)
	}
	if name == "" {
		h.chain.mu.Unlock()
		return fmt.Errorf("indicator name must be non-empty")
	}
	if _, exists := h.st.names[name]; exists {
		h.chain.mu.Unlock()
		return fmt.Errorf("%w: %q on %s", ErrDuplicateIndicator, name, h.st.key)
	}
	h.chain.mu.Unlock()

	ind, err := factory()
	if err != nil {
		return err
	}
	if ind == nil {
		return fmt.Errorf("custom indicator factory returned nil for %q", name)
	}

	h.chain.mu.Lock()
	defer h.chain.mu.Unlock()
	if err := h.checkMutable("BindCustom", name); err != nil {
		return err
	}
	if h.st.customs == nil {
		h.st.customs = make(map[string]CustomIndicator)
	}
	h.st.customs[name] = ind
	return nil
}

// Stats tracks deduplication, late drops, and missing-bar backfill outcomes.
type Stats struct {
	Accepted         int
	Duplicates       int
	LateDropped      int
	BackfillAttempts int
	BackfillHits     int
	MissingSkipped   int
}

// Chain manages synchronized, single-bar-step indicator pipelines isolated per SeriesKey.
// Register each series via RegisterSeries / RegisterSeriesKey, bind indicators on the returned
// SeriesHandle, call Warmup (which freezes bindings), then call OnBar synchronously.
type Chain struct {
	mu     sync.Mutex
	frozen bool
	series map[cta.SeriesKey]*seriesState
	stats  Stats
}

// NewChain creates an empty, mutable indicator chain ready for series registration.
func NewChain() *Chain {
	return &Chain{
		series: make(map[cta.SeriesKey]*seriesState),
	}
}

// RegisterSeries registers a (code, period) series and returns its binding handle.
func (c *Chain) RegisterSeries(code, period string) (*SeriesHandle, error) {
	key, err := cta.MakeSeriesKey(code, period)
	if err != nil {
		return nil, err
	}
	return c.RegisterSeriesKey(key)
}

// RegisterSeriesKey registers a SeriesKey and returns its binding handle.
func (c *Chain) RegisterSeriesKey(key cta.SeriesKey) (*SeriesHandle, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.frozen {
		return nil, fmt.Errorf("%w: RegisterSeries(%s)", ErrAlreadyFrozen, key)
	}
	if _, exists := c.series[key]; exists {
		return nil, fmt.Errorf("%w: %s", ErrDuplicateSeries, key)
	}
	st := newSeriesState(key)
	c.series[key] = st
	return &SeriesHandle{chain: c, st: st}, nil
}

// Freeze locks series registration and indicator definitions so nothing new can be bound afterwards.
func (c *Chain) Freeze() {
	c.mu.Lock()
	c.frozen = true
	c.mu.Unlock()
}

// IsFrozen reports whether indicator definitions are locked.
func (c *Chain) IsFrozen() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.frozen
}

// Warmup freezes bindings and replays historical closed bars synchronously for a registered key.
func (c *Chain) Warmup(key cta.SeriesKey, bars []cta.Bar) (Snapshot, bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	st, ok := c.series[key]
	if !ok {
		return Snapshot{}, false, fmt.Errorf("%w: %s", ErrSeriesNotBound, key)
	}
	for i := 1; i < len(bars); i++ {
		prev := cta.BarCloseTime(key.Period, bars[i-1].Date, bars[i-1].RawTime)
		cur := cta.BarCloseTime(key.Period, bars[i].Date, bars[i].RawTime)
		if cur <= prev {
			return Snapshot{}, false, fmt.Errorf("%w: series=%s prev=%d cur=%d", ErrNonMonotonicBar, key, prev, cur)
		}
	}
	c.frozen = true
	var last Snapshot
	has := false
	for _, b := range bars {
		snap, status := c.pushLocked(st, b)
		if status == StatusAccepted {
			last = snap
			has = true
		}
	}
	return last.Clone(), has, nil
}

func (c *Chain) pushLocked(st *seriesState, bar cta.Bar) (Snapshot, BarStatus) {
	bar.CloseTime = cta.BarCloseTime(st.key.Period, bar.Date, bar.RawTime)
	if st.hasLast {
		if bar.CloseTime == st.lastClose {
			c.stats.Duplicates++
			return st.lastSnap.Clone(), StatusDuplicate
		}
		if bar.CloseTime < st.lastClose {
			c.stats.LateDropped++
			return st.lastSnap.Clone(), StatusLate
		}
	}

	bi := talibind.BarInput{
		Open:   bar.Open,
		High:   bar.High,
		Low:    bar.Low,
		Close:  bar.Close,
		Volume: bar.Volume,
	}

	allReady := len(st.names) > 0
	var values map[string]ValueSnapshot
	ensureValues := func() {
		if values == nil {
			values = make(map[string]ValueSnapshot)
		}
	}

	var smas map[string]ValueSnapshot
	if len(st.smas) > 0 {
		smas = make(map[string]ValueSnapshot, len(st.smas))
		ensureValues()
		for name, ind := range st.smas {
			v := ind.Push(bar.Close)
			r := ind.Ready()
			vs := ValueSnapshot{Value: v, Ready: r}
			smas[name] = vs
			values[name] = vs
			if !r {
				allReady = false
			}
		}
	}
	var emas map[string]ValueSnapshot
	if len(st.emas) > 0 {
		emas = make(map[string]ValueSnapshot, len(st.emas))
		ensureValues()
		for name, ind := range st.emas {
			v := ind.Push(bar.Close)
			r := ind.Ready()
			vs := ValueSnapshot{Value: v, Ready: r}
			emas[name] = vs
			values[name] = vs
			if !r {
				allReady = false
			}
		}
	}
	var macds map[string]MACDResult
	if len(st.macds) > 0 {
		macds = make(map[string]MACDResult, len(st.macds))
		for name, ind := range st.macds {
			mv := ind.Push(bar.Close)
			r := ind.Ready()
			macds[name] = MACDResult{DIF: mv.DIF, Signal: mv.Signal, Hist: mv.Hist, Ready: r}
			if !r {
				allReady = false
			}
		}
	}
	for name, ind := range st.rsis {
		ensureValues()
		v := ind.Push(bar.Close)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.rmas {
		ensureValues()
		v := ind.Push(bar.Close)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.smmas {
		ensureValues()
		v := ind.Push(bar.Close)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.stddevs {
		ensureValues()
		v := ind.Push(bar.Close)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.ccis {
		ensureValues()
		v := ind.PushBar(bi)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.atrs {
		ensureValues()
		v := ind.PushBar(bi)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	for name, ind := range st.atrps {
		ensureValues()
		v := ind.PushBar(bi)
		r := ind.Ready()
		values[name] = ValueSnapshot{Value: v, Ready: r}
		if !r {
			allReady = false
		}
	}
	var bolls map[string]BOLLResult
	if len(st.bolls) > 0 {
		bolls = make(map[string]BOLLResult, len(st.bolls))
		for name, ind := range st.bolls {
			bv := ind.Push(bar.Close)
			r := ind.Ready()
			bolls[name] = BOLLResult{
				Upper: bv.Upper, Middle: bv.Middle, Lower: bv.Lower,
				StdDev: bv.StdDev, Width: bv.Width, Ready: r,
			}
			if !r {
				allReady = false
			}
		}
	}
	var stochs map[string]STOCHResult
	if len(st.stochs) > 0 {
		stochs = make(map[string]STOCHResult, len(st.stochs))
		for name, ind := range st.stochs {
			sv := ind.PushBar(bi)
			r := ind.Ready()
			stochs[name] = STOCHResult{K: sv.K, D: sv.D, Ready: r}
			if !r {
				allReady = false
			}
		}
	}
	var adxs map[string]ADXResult
	if len(st.adxs) > 0 {
		adxs = make(map[string]ADXResult, len(st.adxs))
		for name, ind := range st.adxs {
			av := ind.PushBar(bi)
			r := ind.Ready()
			adxs[name] = ADXResult{ADX: av.ADX, PlusDI: av.PlusDI, MinusDI: av.MinusDI, Ready: r}
			if !r {
				allReady = false
			}
		}
	}
	var keltners map[string]KeltnerResult
	if len(st.keltners) > 0 {
		keltners = make(map[string]KeltnerResult, len(st.keltners))
		for name, ind := range st.keltners {
			kv := ind.PushBar(bi)
			r := ind.Ready()
			keltners[name] = KeltnerResult{Upper: kv.Upper, Middle: kv.Middle, Lower: kv.Lower, Ready: r}
			if !r {
				allReady = false
			}
		}
	}
	var supertrends map[string]SuperTrendResult
	if len(st.supertrends) > 0 {
		supertrends = make(map[string]SuperTrendResult, len(st.supertrends))
		for name, ind := range st.supertrends {
			sv := ind.PushBar(bi)
			r := ind.Ready()
			supertrends[name] = SuperTrendResult{
				Value: sv.Value, UpperBand: sv.UpperBand, LowerBand: sv.LowerBand,
				Direction: sv.Direction, Ready: r,
			}
			if !r {
				allReady = false
			}
		}
	}
	var multi map[string]MultiValueSnapshot
	for name, ind := range st.generics {
		raw := ind.PushBar(bi)
		r := ind.Ready()
		if ind.IsSingleOutput() {
			ensureValues()
			values[name] = ValueSnapshot{Value: ind.SingleValue(), Ready: r}
		} else {
			if multi == nil {
				multi = make(map[string]MultiValueSnapshot)
			}
			multi[name] = MultiValueSnapshot{Fields: raw, Ready: r}
		}
		if !r {
			allReady = false
		}
	}
	var customs map[string]CustomResult
	if len(st.customs) > 0 {
		customs = make(map[string]CustomResult, len(st.customs))
		for name, ind := range st.customs {
			raw := ind.Push(bar)
			var vals map[string]float64
			if len(raw) > 0 {
				vals = make(map[string]float64, len(raw))
				for fk, fv := range raw {
					vals[fk] = fv
				}
			}
			r := ind.Ready()
			customs[name] = CustomResult{Values: vals, Ready: r}
			if !r {
				allReady = false
			}
		}
	}

	snap := Snapshot{
		Key:        st.key,
		Bar:        bar,
		CloseTime:  bar.CloseTime,
		SMA:        smas,
		EMA:        emas,
		MACD:       macds,
		Values:     values,
		Multi:      multi,
		BOLL:       bolls,
		STOCH:      stochs,
		ADX:        adxs,
		Keltner:    keltners,
		SuperTrend: supertrends,
		Custom:     customs,
		AllReady:   allReady,
	}
	st.hasLast = true
	st.lastClose = bar.CloseTime
	st.lastSnap = snap
	c.stats.Accepted++
	return snap.Clone(), StatusAccepted
}

// OnBar feeds one closed bar synchronously into the isolated series state for a registered key.
func (c *Chain) OnBar(key cta.SeriesKey, bar cta.Bar) (Snapshot, BarStatus, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	st, ok := c.series[key]
	if !ok {
		return Snapshot{}, StatusSkippedMissing, fmt.Errorf("%w: %s", ErrSeriesNotBound, key)
	}
	c.frozen = true
	snap, status := c.pushLocked(st, bar)
	return snap, status, nil
}

// Latest returns the most recent accepted same-bar snapshot for key.
func (c *Chain) Latest(key cta.SeriesKey) (Snapshot, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	st, ok := c.series[key]
	if !ok || !st.hasLast {
		return Snapshot{}, false
	}
	return st.lastSnap.Clone(), true
}

// Stats returns a copy of chain deduplication/backfill counters.
func (c *Chain) Stats() Stats {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.stats
}

// EnsureBarAndSnapshot checks whether key has reached expected CloseTime for (curDate, curTime).
// If missing, it performs at most ONE local ctx.GetBars lookup; if still missing, it skips cleanly.
func (c *Chain) EnsureBarAndSnapshot(ctx cta.Context, key cta.SeriesKey, curDate, curTime uint32) (Snapshot, BarStatus, error) {
	expected := cta.ScheduleCloseTime(key.Period, curDate, curTime)
	c.mu.Lock()
	st, ok := c.series[key]
	if !ok {
		c.mu.Unlock()
		return Snapshot{}, StatusSkippedMissing, fmt.Errorf("%w: %s", ErrSeriesNotBound, key)
	}
	c.frozen = true
	if st.hasLast && st.lastClose >= expected {
		snap := st.lastSnap.Clone()
		c.mu.Unlock()
		return snap, StatusAccepted, nil
	}
	c.stats.BackfillAttempts++
	c.mu.Unlock()

	bars, gerr := ctx.GetBars(key.WTCode(), key.Period, 2)
	if gerr != nil {
		return Snapshot{}, StatusSkippedMissing, gerr
	}
	for _, b := range bars {
		ct := cta.BarCloseTime(key.Period, b.Date, b.RawTime)
		if ct == expected {
			c.mu.Lock()
			snap, status := c.pushLocked(st, b)
			if status == StatusAccepted {
				c.stats.BackfillHits++
			}
			c.mu.Unlock()
			return snap, status, nil
		}
	}
	c.mu.Lock()
	if st.hasLast && st.lastClose >= expected {
		snap := st.lastSnap.Clone()
		c.mu.Unlock()
		return snap, StatusAccepted, nil
	}
	c.stats.MissingSkipped++
	c.mu.Unlock()
	return Snapshot{}, StatusSkippedMissing, nil
}
