package talibind

import (
	"fmt"
	"math"

	talib "ta-lib.github.io/go"
)

// BarInput carries plain OHLCV inputs without exposing TA-Lib types outside internal/talibind.
type BarInput struct {
	Open   float64
	High   float64
	Low    float64
	Close  float64
	Volume float64
}

func isFinite(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0)
}

func hlcFinite(b BarInput) bool {
	return isFinite(b.High) && isFinite(b.Low) && isFinite(b.Close)
}

func dropOldest(s []float64) []float64 {
	if len(s) == 0 {
		return s
	}
	copy(s, s[1:])
	return s[:len(s)-1]
}

// --- SMA ---

type SMA struct {
	core      *talib.Core
	window    int
	minBars   int
	buf       []float64
	stream    *talib.SMAStream
	val       float64
	nonFinite bool
}

func NewSMA(window int) (*SMA, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid SMA window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.SMALookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid SMA window %d: %w", window, err)
	}
	return &SMA{
		core:    core,
		window:  window,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (s *SMA) Push(v float64) float64 {
	if !isFinite(v) {
		s.nonFinite = true
		return math.NaN()
	}
	s.nonFinite = false
	if s.stream != nil {
		val, err := s.stream.Update(v)
		if err != nil || !isFinite(val) {
			s.nonFinite = true
			return math.NaN()
		}
		s.val = val
		return val
	}
	s.buf = append(s.buf, v)
	if len(s.buf) < s.minBars {
		return 0
	}
	st, val, err := s.core.SMAOpen(s.buf, s.window)
	if err != nil {
		s.buf = dropOldest(s.buf)
		s.nonFinite = true
		return math.NaN()
	}
	s.stream = st
	s.buf = nil
	s.val = val
	return val
}

func (s *SMA) Value() float64 { return s.val }
func (s *SMA) Ready() bool    { return s.stream != nil && !s.nonFinite && isFinite(s.val) }

// --- EMA ---

type EMA struct {
	core      *talib.Core
	window    int
	minBars   int
	buf       []float64
	stream    *talib.EMAStream
	val       float64
	nonFinite bool
}

func NewEMA(window int) (*EMA, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid EMA window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.EMALookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid EMA window %d: %w", window, err)
	}
	return &EMA{
		core:    core,
		window:  window,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (e *EMA) Push(v float64) float64 {
	if !isFinite(v) {
		e.nonFinite = true
		return math.NaN()
	}
	e.nonFinite = false
	if e.stream != nil {
		val, err := e.stream.Update(v)
		if err != nil || !isFinite(val) {
			e.nonFinite = true
			return math.NaN()
		}
		e.val = val
		return val
	}
	e.buf = append(e.buf, v)
	if len(e.buf) < e.minBars {
		return 0
	}
	st, val, err := e.core.EMAOpen(e.buf, e.window)
	if err != nil {
		e.buf = dropOldest(e.buf)
		e.nonFinite = true
		return math.NaN()
	}
	e.stream = st
	e.buf = nil
	e.val = val
	return val
}

func (e *EMA) Value() float64 { return e.val }
func (e *EMA) Ready() bool    { return e.stream != nil && !e.nonFinite && isFinite(e.val) }

// --- MACD ---

type MACDValue struct {
	DIF    float64
	Signal float64
	Hist   float64
}

type MACD struct {
	core      *talib.Core
	fast      int
	slow      int
	signal    int
	minBars   int
	buf       []float64
	stream    *talib.MACDStream
	val       MACDValue
	nonFinite bool
}

func NewMACD(fast, slow, signal int) (*MACD, error) {
	if fast < 2 || slow < 2 || signal < 1 || fast >= slow {
		return nil, fmt.Errorf("invalid MACD parameters (%d,%d,%d): require fast>=2, slow>=2, signal>=1, fast<slow", fast, slow, signal)
	}
	core := talib.NewCore()
	lb, err := core.MACDLookback(fast, slow, signal)
	if err != nil {
		return nil, fmt.Errorf("invalid MACD parameters (%d,%d,%d): %w", fast, slow, signal, err)
	}
	return &MACD{
		core:    core,
		fast:    fast,
		slow:    slow,
		signal:  signal,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (m *MACD) Push(v float64) MACDValue {
	if !isFinite(v) {
		m.nonFinite = true
		return MACDValue{}
	}
	m.nonFinite = false
	if m.stream != nil {
		dif, sig, hist, err := m.stream.Update(v)
		if err != nil || !isFinite(dif) || !isFinite(sig) || !isFinite(hist) {
			m.nonFinite = true
			return MACDValue{}
		}
		m.val = MACDValue{DIF: dif, Signal: sig, Hist: hist}
		return m.val
	}
	m.buf = append(m.buf, v)
	if len(m.buf) < m.minBars {
		return MACDValue{}
	}
	st, dif, sig, hist, err := m.core.MACDOpen(m.buf, m.fast, m.slow, m.signal)
	if err != nil {
		m.buf = dropOldest(m.buf)
		m.nonFinite = true
		return MACDValue{}
	}
	m.stream = st
	m.buf = nil
	m.val = MACDValue{DIF: dif, Signal: sig, Hist: hist}
	return m.val
}

func (m *MACD) Value() MACDValue { return m.val }
func (m *MACD) Ready() bool {
	return m.stream != nil && !m.nonFinite && isFinite(m.val.DIF) && isFinite(m.val.Signal) && isFinite(m.val.Hist)
}

// --- RSI ---

type RSI struct {
	core      *talib.Core
	window    int
	minBars   int
	buf       []float64
	stream    *talib.RSIStream
	val       float64
	nonFinite bool
}

func NewRSI(window int) (*RSI, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid RSI window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.RSILookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid RSI window %d: %w", window, err)
	}
	return &RSI{
		core:    core,
		window:  window,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (r *RSI) Push(v float64) float64 {
	if !isFinite(v) {
		r.nonFinite = true
		return math.NaN()
	}
	r.nonFinite = false
	if r.stream != nil {
		val, err := r.stream.Update(v)
		if err != nil || !isFinite(val) {
			r.nonFinite = true
			return math.NaN()
		}
		r.val = val
		return val
	}
	r.buf = append(r.buf, v)
	if len(r.buf) < r.minBars {
		return 0
	}
	st, val, err := r.core.RSIOpen(r.buf, r.window)
	if err != nil {
		r.buf = dropOldest(r.buf)
		r.nonFinite = true
		return math.NaN()
	}
	r.stream = st
	r.buf = nil
	r.val = val
	return val
}

func (r *RSI) Value() float64 { return r.val }
func (r *RSI) Ready() bool    { return r.stream != nil && !r.nonFinite && isFinite(r.val) }

// --- RMA (Wilder's Moving Average) ---

type RMA struct {
	core      *talib.Core
	window    int
	minBars   int
	buf       []float64
	stream    *talib.RMAStream
	val       float64
	nonFinite bool
}

func NewRMA(window int) (*RMA, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid RMA window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.RMALookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid RMA window %d: %w", window, err)
	}
	return &RMA{
		core:    core,
		window:  window,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (r *RMA) Push(v float64) float64 {
	if !isFinite(v) {
		r.nonFinite = true
		return math.NaN()
	}
	r.nonFinite = false
	if r.stream != nil {
		val, err := r.stream.Update(v)
		if err != nil || !isFinite(val) {
			r.nonFinite = true
			return math.NaN()
		}
		r.val = val
		return val
	}
	r.buf = append(r.buf, v)
	if len(r.buf) < r.minBars {
		return 0
	}
	st, val, err := r.core.RMAOpen(r.buf, r.window)
	if err != nil {
		r.buf = dropOldest(r.buf)
		r.nonFinite = true
		return math.NaN()
	}
	r.stream = st
	r.buf = nil
	r.val = val
	return val
}

func (r *RMA) Value() float64 { return r.val }
func (r *RMA) Ready() bool    { return r.stream != nil && !r.nonFinite && isFinite(r.val) }

// --- SMMA (Smoothed Moving Average, mathematically identical to Wilder's RMA) ---

type SMMA struct {
	inner *RMA
}

func NewSMMA(window int) (*SMMA, error) {
	inner, err := NewRMA(window)
	if err != nil {
		return nil, fmt.Errorf("invalid SMMA window %d: %w", window, err)
	}
	return &SMMA{inner: inner}, nil
}

func (s *SMMA) Push(v float64) float64 { return s.inner.Push(v) }
func (s *SMMA) Value() float64         { return s.inner.Value() }
func (s *SMMA) Ready() bool            { return s.inner.Ready() }

// --- StdDev ---

type StdDev struct {
	core      *talib.Core
	window    int
	minBars   int
	buf       []float64
	stream    *talib.STDDEVStream
	val       float64
	nonFinite bool
}

func NewStdDev(window int) (*StdDev, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid StdDev window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.STDDEVLookback(window, 1.0)
	if err != nil {
		return nil, fmt.Errorf("invalid StdDev window %d: %w", window, err)
	}
	return &StdDev{
		core:    core,
		window:  window,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (s *StdDev) Push(v float64) float64 {
	if !isFinite(v) {
		s.nonFinite = true
		return math.NaN()
	}
	s.nonFinite = false
	if s.stream != nil {
		val, err := s.stream.Update(v)
		if err != nil || !isFinite(val) {
			s.nonFinite = true
			return math.NaN()
		}
		s.val = val
		return val
	}
	s.buf = append(s.buf, v)
	if len(s.buf) < s.minBars {
		return 0
	}
	st, val, err := s.core.STDDEVOpen(s.buf, s.window, 1.0)
	if err != nil {
		s.buf = dropOldest(s.buf)
		s.nonFinite = true
		return math.NaN()
	}
	s.stream = st
	s.buf = nil
	s.val = val
	return val
}

func (s *StdDev) Value() float64 { return s.val }
func (s *StdDev) Ready() bool    { return s.stream != nil && !s.nonFinite && isFinite(s.val) }

// --- CCI ---

type CCI struct {
	core      *talib.Core
	window    int
	minBars   int
	h, l, c   []float64
	stream    *talib.CCIStream
	val       float64
	nonFinite bool
}

func NewCCI(window int) (*CCI, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid CCI window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.CCILookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid CCI window %d: %w", window, err)
	}
	return &CCI{
		core:    core,
		window:  window,
		minBars: lb + 1,
		h:       make([]float64, 0, lb+1),
		l:       make([]float64, 0, lb+1),
		c:       make([]float64, 0, lb+1),
	}, nil
}

func (c *CCI) PushBar(b BarInput) float64 {
	if !hlcFinite(b) {
		c.nonFinite = true
		return math.NaN()
	}
	c.nonFinite = false
	if c.stream != nil {
		val, err := c.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(val) {
			c.nonFinite = true
			return math.NaN()
		}
		c.val = val
		return val
	}
	c.h = append(c.h, b.High)
	c.l = append(c.l, b.Low)
	c.c = append(c.c, b.Close)
	if len(c.c) < c.minBars {
		return 0
	}
	st, val, err := c.core.CCIOpen(c.h, c.l, c.c, c.window)
	if err != nil {
		c.h, c.l, c.c = dropOldest(c.h), dropOldest(c.l), dropOldest(c.c)
		c.nonFinite = true
		return math.NaN()
	}
	c.stream = st
	c.h, c.l, c.c = nil, nil, nil
	c.val = val
	return val
}

func (c *CCI) Value() float64 { return c.val }
func (c *CCI) Ready() bool    { return c.stream != nil && !c.nonFinite && isFinite(c.val) }

// --- ATR ---

type ATR struct {
	core      *talib.Core
	window    int
	minBars   int
	h, l, c   []float64
	stream    *talib.ATRStream
	val       float64
	nonFinite bool
}

func NewATR(window int) (*ATR, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid ATR window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.ATRLookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid ATR window %d: %w", window, err)
	}
	return &ATR{
		core:    core,
		window:  window,
		minBars: lb + 1,
		h:       make([]float64, 0, lb+1),
		l:       make([]float64, 0, lb+1),
		c:       make([]float64, 0, lb+1),
	}, nil
}

func (a *ATR) PushBar(b BarInput) float64 {
	if !hlcFinite(b) {
		a.nonFinite = true
		return math.NaN()
	}
	a.nonFinite = false
	if a.stream != nil {
		val, err := a.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(val) {
			a.nonFinite = true
			return math.NaN()
		}
		a.val = val
		return val
	}
	a.h = append(a.h, b.High)
	a.l = append(a.l, b.Low)
	a.c = append(a.c, b.Close)
	if len(a.c) < a.minBars {
		return 0
	}
	st, val, err := a.core.ATROpen(a.h, a.l, a.c, a.window)
	if err != nil {
		a.h, a.l, a.c = dropOldest(a.h), dropOldest(a.l), dropOldest(a.c)
		a.nonFinite = true
		return math.NaN()
	}
	a.stream = st
	a.h, a.l, a.c = nil, nil, nil
	a.val = val
	return val
}

func (a *ATR) Value() float64 { return a.val }
func (a *ATR) Ready() bool    { return a.stream != nil && !a.nonFinite && isFinite(a.val) }

// --- ATRP (Normalized ATR: ATR / Close * 100 via TA-Lib NATR) ---

type ATRP struct {
	core      *talib.Core
	window    int
	minBars   int
	h, l, c   []float64
	stream    *talib.NATRStream
	val       float64
	nonFinite bool
}

func NewATRP(window int) (*ATRP, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid ATRP window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.NATRLookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid ATRP window %d: %w", window, err)
	}
	return &ATRP{
		core:    core,
		window:  window,
		minBars: lb + 1,
		h:       make([]float64, 0, lb+1),
		l:       make([]float64, 0, lb+1),
		c:       make([]float64, 0, lb+1),
	}, nil
}

func (a *ATRP) PushBar(b BarInput) float64 {
	if !hlcFinite(b) {
		a.nonFinite = true
		return math.NaN()
	}
	a.nonFinite = false
	if a.stream != nil {
		val, err := a.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(val) {
			a.nonFinite = true
			return math.NaN()
		}
		a.val = val
		return val
	}
	a.h = append(a.h, b.High)
	a.l = append(a.l, b.Low)
	a.c = append(a.c, b.Close)
	if len(a.c) < a.minBars {
		return 0
	}
	st, val, err := a.core.NATROpen(a.h, a.l, a.c, a.window)
	if err != nil {
		a.h, a.l, a.c = dropOldest(a.h), dropOldest(a.l), dropOldest(a.c)
		a.nonFinite = true
		return math.NaN()
	}
	a.stream = st
	a.h, a.l, a.c = nil, nil, nil
	a.val = val
	return val
}

func (a *ATRP) Value() float64 { return a.val }
func (a *ATRP) Ready() bool    { return a.stream != nil && !a.nonFinite && isFinite(a.val) }

// --- BOLL (Bollinger Bands) ---

type BOLLValue struct {
	Upper  float64
	Middle float64
	Lower  float64
	StdDev float64
	Width  float64
}

type BOLL struct {
	core      *talib.Core
	window    int
	k         float64
	minBars   int
	buf       []float64
	stream    *talib.BBANDSStream
	sdStream  *talib.STDDEVStream
	val       BOLLValue
	nonFinite bool
}

func NewBOLL(window int, k float64) (*BOLL, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid BOLL window %d: must be >= 1", window)
	}
	if !isFinite(k) || k <= 0 {
		return nil, fmt.Errorf("invalid BOLL k %v", k)
	}
	core := talib.NewCore()
	lb, err := core.BBANDSLookback(window, k, k, talib.MATypeSMA)
	if err != nil {
		return nil, fmt.Errorf("invalid BOLL window %d: %w", window, err)
	}
	return &BOLL{
		core:    core,
		window:  window,
		k:       k,
		minBars: lb + 1,
		buf:     make([]float64, 0, lb+1),
	}, nil
}

func (b *BOLL) compute(up, mid, lo, sd float64) BOLLValue {
	w := 0.0
	if mid != 0 {
		w = (up - lo) / mid
	}
	return BOLLValue{Upper: up, Middle: mid, Lower: lo, StdDev: sd, Width: w}
}

func (b *BOLL) Push(v float64) BOLLValue {
	if !isFinite(v) {
		b.nonFinite = true
		return BOLLValue{}
	}
	b.nonFinite = false
	if b.stream != nil {
		up, mid, lo, err1 := b.stream.Update(v)
		sd, err2 := b.sdStream.Update(v)
		if err1 != nil || err2 != nil || !isFinite(up) || !isFinite(mid) || !isFinite(lo) || !isFinite(sd) {
			b.nonFinite = true
			return BOLLValue{}
		}
		b.val = b.compute(up, mid, lo, sd)
		return b.val
	}
	b.buf = append(b.buf, v)
	if len(b.buf) < b.minBars {
		return BOLLValue{}
	}
	st, up, mid, lo, err1 := b.core.BBANDSOpen(b.buf, b.window, b.k, b.k, talib.MATypeSMA)
	sdSt, sd, err2 := b.core.STDDEVOpen(b.buf, b.window, 1.0)
	if err1 != nil || err2 != nil {
		b.buf = dropOldest(b.buf)
		b.nonFinite = true
		return BOLLValue{}
	}
	b.stream = st
	b.sdStream = sdSt
	b.buf = nil
	b.val = b.compute(up, mid, lo, sd)
	return b.val
}

func (b *BOLL) Value() BOLLValue { return b.val }
func (b *BOLL) Ready() bool {
	return b.stream != nil && !b.nonFinite &&
		isFinite(b.val.Upper) && isFinite(b.val.Middle) && isFinite(b.val.Lower) &&
		isFinite(b.val.StdDev) && isFinite(b.val.Width)
}

// --- STOCH (Stochastic Oscillator %K, %D) ---

type STOCHValue struct {
	K float64
	D float64
}

type STOCH struct {
	core      *talib.Core
	kWindow   int
	dWindow   int
	minBars   int
	h, l, c   []float64
	stream    *talib.STOCHStream
	val       STOCHValue
	nonFinite bool
}

func NewSTOCH(kWindow, dWindow int) (*STOCH, error) {
	if kWindow < 1 || dWindow < 1 {
		return nil, fmt.Errorf("invalid STOCH windows (%d,%d): must be >= 1", kWindow, dWindow)
	}
	core := talib.NewCore()
	lb, err := core.STOCHLookback(kWindow, 1, talib.MATypeSMA, dWindow, talib.MATypeSMA)
	if err != nil {
		return nil, fmt.Errorf("invalid STOCH windows (%d,%d): %w", kWindow, dWindow, err)
	}
	return &STOCH{
		core:    core,
		kWindow: kWindow,
		dWindow: dWindow,
		minBars: lb + 1,
		h:       make([]float64, 0, lb+1),
		l:       make([]float64, 0, lb+1),
		c:       make([]float64, 0, lb+1),
	}, nil
}

func (s *STOCH) PushBar(b BarInput) STOCHValue {
	if !hlcFinite(b) {
		s.nonFinite = true
		return STOCHValue{}
	}
	s.nonFinite = false
	if s.stream != nil {
		k, d, err := s.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(k) || !isFinite(d) {
			s.nonFinite = true
			return STOCHValue{}
		}
		s.val = STOCHValue{K: k, D: d}
		return s.val
	}
	s.h = append(s.h, b.High)
	s.l = append(s.l, b.Low)
	s.c = append(s.c, b.Close)
	if len(s.c) < s.minBars {
		return STOCHValue{}
	}
	st, k, d, err := s.core.STOCHOpen(s.h, s.l, s.c, s.kWindow, 1, talib.MATypeSMA, s.dWindow, talib.MATypeSMA)
	if err != nil {
		s.h, s.l, s.c = dropOldest(s.h), dropOldest(s.l), dropOldest(s.c)
		s.nonFinite = true
		return STOCHValue{}
	}
	s.stream = st
	s.h, s.l, s.c = nil, nil, nil
	s.val = STOCHValue{K: k, D: d}
	return s.val
}

func (s *STOCH) Value() STOCHValue { return s.val }
func (s *STOCH) Ready() bool {
	return s.stream != nil && !s.nonFinite && isFinite(s.val.K) && isFinite(s.val.D)
}

// --- ADX (+DI, -DI, ADX) ---

type ADXValue struct {
	ADX     float64
	PlusDI  float64
	MinusDI float64
}

type ADX struct {
	core      *talib.Core
	window    int
	minBars   int
	h, l, c   []float64
	adxSt     *talib.ADXStream
	plusSt    *talib.PLUS_DIStream
	minusSt   *talib.MINUS_DIStream
	val       ADXValue
	nonFinite bool
}

func NewADX(window int) (*ADX, error) {
	if window < 1 {
		return nil, fmt.Errorf("invalid ADX window %d: must be >= 1", window)
	}
	core := talib.NewCore()
	lb, err := core.ADXLookback(window)
	if err != nil {
		return nil, fmt.Errorf("invalid ADX window %d: %w", window, err)
	}
	return &ADX{
		core:    core,
		window:  window,
		minBars: lb + 1,
		h:       make([]float64, 0, lb+1),
		l:       make([]float64, 0, lb+1),
		c:       make([]float64, 0, lb+1),
	}, nil
}

func (a *ADX) PushBar(b BarInput) ADXValue {
	if !hlcFinite(b) {
		a.nonFinite = true
		return ADXValue{}
	}
	a.nonFinite = false
	if a.adxSt != nil {
		adx, err1 := a.adxSt.Update(b.High, b.Low, b.Close)
		pdi, err2 := a.plusSt.Update(b.High, b.Low, b.Close)
		mdi, err3 := a.minusSt.Update(b.High, b.Low, b.Close)
		if err1 != nil || err2 != nil || err3 != nil || !isFinite(adx) || !isFinite(pdi) || !isFinite(mdi) {
			a.nonFinite = true
			return ADXValue{}
		}
		a.val = ADXValue{ADX: adx, PlusDI: pdi, MinusDI: mdi}
		return a.val
	}
	a.h = append(a.h, b.High)
	a.l = append(a.l, b.Low)
	a.c = append(a.c, b.Close)
	if len(a.c) < a.minBars {
		return ADXValue{}
	}
	adxSt, adx, err1 := a.core.ADXOpen(a.h, a.l, a.c, a.window)
	plusSt, pdi, err2 := a.core.PLUS_DIOpen(a.h, a.l, a.c, a.window)
	minusSt, mdi, err3 := a.core.MINUS_DIOpen(a.h, a.l, a.c, a.window)
	if err1 != nil || err2 != nil || err3 != nil {
		a.h, a.l, a.c = dropOldest(a.h), dropOldest(a.l), dropOldest(a.c)
		a.nonFinite = true
		return ADXValue{}
	}
	a.adxSt = adxSt
	a.plusSt = plusSt
	a.minusSt = minusSt
	a.h, a.l, a.c = nil, nil, nil
	a.val = ADXValue{ADX: adx, PlusDI: pdi, MinusDI: mdi}
	return a.val
}

func (a *ADX) Value() ADXValue { return a.val }
func (a *ADX) Ready() bool {
	return a.adxSt != nil && !a.nonFinite && isFinite(a.val.ADX) && isFinite(a.val.PlusDI) && isFinite(a.val.MinusDI)
}

// --- Keltner Channels (TA-Lib KC) ---

type KeltnerValue struct {
	Upper  float64
	Middle float64
	Lower  float64
}

type Keltner struct {
	core       *talib.Core
	emaWindow  int
	atrWindow  int
	multiplier float64
	minBars    int
	h, l, c    []float64
	stream     *talib.KCStream
	val        KeltnerValue
	nonFinite  bool
}

func NewKeltner(emaWindow, atrWindow int, multiplier float64) (*Keltner, error) {
	if emaWindow < 1 || atrWindow < 1 {
		return nil, fmt.Errorf("invalid Keltner windows (%d,%d): must be >= 1", emaWindow, atrWindow)
	}
	if !isFinite(multiplier) || multiplier <= 0 {
		return nil, fmt.Errorf("invalid Keltner multiplier %v", multiplier)
	}
	core := talib.NewCore()
	lb, err := core.KCLookback(emaWindow, atrWindow, multiplier)
	if err != nil {
		return nil, fmt.Errorf("invalid Keltner params (%d,%d,%v): %w", emaWindow, atrWindow, multiplier, err)
	}
	return &Keltner{
		core:       core,
		emaWindow:  emaWindow,
		atrWindow:  atrWindow,
		multiplier: multiplier,
		minBars:    lb + 1,
		h:          make([]float64, 0, lb+1),
		l:          make([]float64, 0, lb+1),
		c:          make([]float64, 0, lb+1),
	}, nil
}

func (k *Keltner) PushBar(b BarInput) KeltnerValue {
	if !hlcFinite(b) {
		k.nonFinite = true
		return KeltnerValue{}
	}
	k.nonFinite = false
	if k.stream != nil {
		up, mid, lo, err := k.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(up) || !isFinite(mid) || !isFinite(lo) {
			k.nonFinite = true
			return KeltnerValue{}
		}
		k.val = KeltnerValue{Upper: up, Middle: mid, Lower: lo}
		return k.val
	}
	k.h = append(k.h, b.High)
	k.l = append(k.l, b.Low)
	k.c = append(k.c, b.Close)
	if len(k.c) < k.minBars {
		return KeltnerValue{}
	}
	st, up, mid, lo, err := k.core.KCOpen(k.h, k.l, k.c, k.emaWindow, k.atrWindow, k.multiplier)
	if err != nil {
		k.h, k.l, k.c = dropOldest(k.h), dropOldest(k.l), dropOldest(k.c)
		k.nonFinite = true
		return KeltnerValue{}
	}
	k.stream = st
	k.h, k.l, k.c = nil, nil, nil
	k.val = KeltnerValue{Upper: up, Middle: mid, Lower: lo}
	return k.val
}

func (k *Keltner) Value() KeltnerValue { return k.val }
func (k *Keltner) Ready() bool {
	return k.stream != nil && !k.nonFinite && isFinite(k.val.Upper) && isFinite(k.val.Middle) && isFinite(k.val.Lower)
}

// --- SuperTrend (TA-Lib SUPERTREND) ---

type SuperTrendValue struct {
	Value     float64
	UpperBand float64
	LowerBand float64
	Direction int // +1 uptrend, -1 downtrend
}

type SuperTrend struct {
	core       *talib.Core
	atrWindow  int
	multiplier float64
	minBars    int
	h, l, c    []float64
	stream     *talib.SUPERTRENDStream
	val        SuperTrendValue
	nonFinite  bool
}

func NewSuperTrend(atrWindow int, multiplier float64) (*SuperTrend, error) {
	if atrWindow < 1 {
		return nil, fmt.Errorf("invalid SuperTrend atrWindow %d: must be >= 1", atrWindow)
	}
	if !isFinite(multiplier) || multiplier <= 0 {
		return nil, fmt.Errorf("invalid SuperTrend multiplier %v", multiplier)
	}
	core := talib.NewCore()
	lb, err := core.SUPERTRENDLookback(atrWindow, multiplier)
	if err != nil {
		return nil, fmt.Errorf("invalid SuperTrend params (%d,%v): %w", atrWindow, multiplier, err)
	}
	return &SuperTrend{
		core:       core,
		atrWindow:  atrWindow,
		multiplier: multiplier,
		minBars:    lb + 1,
		h:          make([]float64, 0, lb+1),
		l:          make([]float64, 0, lb+1),
		c:          make([]float64, 0, lb+1),
	}, nil
}

func (s *SuperTrend) makeVal(v float64, dir int32) SuperTrendValue {
	d := int(dir)
	var up, lo float64
	if d >= 0 {
		lo = v
	} else {
		up = v
	}
	return SuperTrendValue{Value: v, UpperBand: up, LowerBand: lo, Direction: d}
}

func (s *SuperTrend) PushBar(b BarInput) SuperTrendValue {
	if !hlcFinite(b) {
		s.nonFinite = true
		return SuperTrendValue{}
	}
	s.nonFinite = false
	if s.stream != nil {
		v, dir, err := s.stream.Update(b.High, b.Low, b.Close)
		if err != nil || !isFinite(v) {
			s.nonFinite = true
			return SuperTrendValue{}
		}
		s.val = s.makeVal(v, dir)
		return s.val
	}
	s.h = append(s.h, b.High)
	s.l = append(s.l, b.Low)
	s.c = append(s.c, b.Close)
	if len(s.c) < s.minBars {
		return SuperTrendValue{}
	}
	st, v, dir, err := s.core.SUPERTRENDOpen(s.h, s.l, s.c, s.atrWindow, s.multiplier)
	if err != nil {
		s.h, s.l, s.c = dropOldest(s.h), dropOldest(s.l), dropOldest(s.c)
		s.nonFinite = true
		return SuperTrendValue{}
	}
	s.stream = st
	s.h, s.l, s.c = nil, nil, nil
	s.val = s.makeVal(v, dir)
	return s.val
}

func (s *SuperTrend) Value() SuperTrendValue { return s.val }
func (s *SuperTrend) Ready() bool            { return s.stream != nil && !s.nonFinite && isFinite(s.val.Value) }
