package indicator

import (
	"errors"
	"math"
	"os/exec"
	"strings"
	"testing"

	"wondertrader/wtgo/pkg/cta"
)

func makeDailyBars(dates []uint32, closes []float64) []cta.Bar {
	out := make([]cta.Bar, len(dates))
	for i := range dates {
		out[i] = cta.Bar{
			Date:      dates[i],
			CloseTime: uint64(dates[i]),
			Open:      closes[i] - 0.1,
			High:      closes[i] + 0.5,
			Low:       closes[i] - 0.5,
			Close:     closes[i],
			Volume:    1000 + float64(i)*10,
		}
	}
	return out
}

func TestBindThenWarmupAndFreezeGuard(t *testing.T) {
	ch := NewChain()
	h, err := ch.RegisterSeries("SSE.ETF.510300", "d1")
	if err != nil {
		t.Fatal(err)
	}
	if err := h.BindSMA("sma3", 3); err != nil {
		t.Fatal(err)
	}
	if err := h.BindEMA("ema3", 3); err != nil {
		t.Fatal(err)
	}
	if err := h.BindMACD("macd", 2, 4, 2); err != nil {
		t.Fatal(err)
	}
	if !errors.Is(h.BindSMA("sma3", 5), ErrDuplicateIndicator) {
		t.Fatal("expected duplicate indicator name on same series to return ErrDuplicateIndicator")
	}

	key := h.Key()
	snap, ok, err := ch.Warmup(key, makeDailyBars([]uint32{20240101, 20240102, 20240103}, []float64{10, 11, 12}))
	if err != nil || !ok {
		t.Fatalf("warmup failed: ok=%v err=%v", ok, err)
	}
	if !ch.IsFrozen() {
		t.Fatal("expected chain frozen after warmup")
	}
	if !errors.Is(h.BindSMA("sma5", 5), ErrAlreadyFrozen) {
		t.Fatal("expected BindSMA after warmup to return ErrAlreadyFrozen")
	}
	if _, err := ch.RegisterSeries("SSE.ETF.510050", "d1"); !errors.Is(err, ErrAlreadyFrozen) {
		t.Fatal("expected RegisterSeries after warmup to return ErrAlreadyFrozen")
	}
	if !snap.SMA["sma3"].Ready || math.Abs(snap.SMA["sma3"].Value-11.0) > 1e-12 {
		t.Fatalf("unexpected SMA3: %+v", snap.SMA["sma3"])
	}
	// Verify SMA/EMA mirrored into Values
	if snap.Values["sma3"] != snap.SMA["sma3"] || snap.Values["ema3"] != snap.EMA["ema3"] {
		t.Fatalf("expected Values to mirror SMA/EMA: %+v", snap.Values)
	}
	if !snap.EMA["ema3"].Ready {
		t.Fatalf("expected EMA3 ready")
	}
	if snap.MACD["macd"].Ready || snap.Ready() {
		t.Fatalf("expected MACD(2,4,2) not ready after 3 bars (needs 5)")
	}
	if snap.CloseTime != 20240103 || snap.Bar.Close != 12 {
		t.Fatalf("same-bar snapshot mismatch: %+v", snap)
	}

	// Bar 4 & 5 -> MACD becomes ready
	_, _, _ = ch.OnBar(key, cta.Bar{Date: 20240104, Close: 13})
	snap5, st, err := ch.OnBar(key, cta.Bar{Date: 20240105, Close: 14})
	if err != nil || st != StatusAccepted || !snap5.Ready() {
		t.Fatalf("expected bar 5 ready: st=%v ready=%v err=%v", st, snap5.Ready(), err)
	}
}

func TestPerSeriesHeterogeneousBindingsAndUnregisteredRejected(t *testing.T) {
	ch := NewChain()
	hM5, err := ch.RegisterSeries("SSE.ETF.510300", "m5")
	if err != nil {
		t.Fatal(err)
	}
	hD1, err := ch.RegisterSeries("SSE.ETF.510300", "d1")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := ch.RegisterSeries("SSE.ETF.510300", "m5"); !errors.Is(err, ErrDuplicateSeries) {
		t.Fatal("expected duplicate series registration error")
	}

	// Same name allowed across distinct series; different indicator sets per series!
	_ = hM5.BindBOLL("band", 3, 2.0)
	_ = hM5.BindRSI("rsi", 2)
	_ = hD1.BindSuperTrend("band", 2, 2.0)
	_ = hD1.BindADX("adx", 2)

	// Unregistered series must return ErrSeriesNotBound AND must NOT freeze the chain.
	unreg, _ := cta.MakeSeriesKey("SSE.ETF.510050", "d1")
	if _, _, err := ch.OnBar(unreg, cta.Bar{Date: 20240102, Close: 10}); !errors.Is(err, ErrSeriesNotBound) {
		t.Fatalf("expected ErrSeriesNotBound on OnBar, got %v", err)
	}
	if _, _, err := ch.Warmup(unreg, nil); !errors.Is(err, ErrSeriesNotBound) {
		t.Fatalf("expected ErrSeriesNotBound on Warmup, got %v", err)
	}
	if ch.IsFrozen() {
		t.Fatal("failed OnBar/Warmup for unregistered series must not freeze chain")
	}

	// Non-monotonic warmup must fail without freezing.
	badBars := makeDailyBars([]uint32{20240103, 20240102}, []float64{10, 11})
	if _, _, err := ch.Warmup(hD1.Key(), badBars); !errors.Is(err, ErrNonMonotonicBar) {
		t.Fatalf("expected ErrNonMonotonicBar, got %v", err)
	}
	if ch.IsFrozen() {
		t.Fatal("failed non-monotonic Warmup must not freeze chain")
	}

	bars := makeDailyBars([]uint32{20240102, 20240103, 20240104, 20240105, 20240106}, []float64{10, 11, 10.5, 12, 13})
	_, _, err = ch.Warmup(hD1.Key(), bars)
	if err != nil {
		t.Fatal(err)
	}
	snapD1, ok := ch.Latest(hD1.Key())
	if !ok || !snapD1.Ready() {
		t.Fatalf("expected d1 ready: ok=%v snap=%+v", ok, snapD1)
	}
	if len(snapD1.BOLL) != 0 || len(snapD1.SuperTrend) != 1 || len(snapD1.ADX) != 1 {
		t.Fatalf("unexpected d1 indicator sets: boll=%d st=%d adx=%d", len(snapD1.BOLL), len(snapD1.SuperTrend), len(snapD1.ADX))
	}
}

type sumCustomInd struct {
	count int
	sum   float64
}

func (s *sumCustomInd) Push(bar cta.Bar) map[string]float64 {
	s.count++
	s.sum += bar.Close
	return map[string]float64{"sum": s.sum, "avg": s.sum / float64(s.count)}
}

func (s *sumCustomInd) Ready() bool { return s.count >= 2 }

func TestAll15BuiltinsAndCustomDeepClone(t *testing.T) {
	ch := NewChain()
	h, err := ch.RegisterSeries("SSE.ETF.510300", "d1")
	if err != nil {
		t.Fatal(err)
	}
	binds := []error{
		h.BindSMA("sma", 3),
		h.BindEMA("ema", 3),
		h.BindMACD("macd", 2, 4, 2),
		h.BindRSI("rsi", 3),
		h.BindRMA("rma", 3),
		h.BindSMMA("smma", 3),
		h.BindStdDev("sd", 3),
		h.BindCCI("cci", 3),
		h.BindATR("atr", 3),
		h.BindATRP("atrp", 3),
		h.BindBOLL("boll", 3, 2.0),
		h.BindSTOCH("stoch", 3, 2),
		h.BindADX("adx", 3),
		h.BindKeltner("kc", 3, 3, 2.0),
		h.BindSuperTrend("st", 3, 2.0),
		h.BindCustom("custom", func() (CustomIndicator, error) { return &sumCustomInd{}, nil }),
	}
	for _, berr := range binds {
		if berr != nil {
			t.Fatal(berr)
		}
	}

	dates := make([]uint32, 20)
	closes := make([]float64, 20)
	for i := 0; i < 20; i++ {
		dates[i] = uint32(20240101 + i)
		closes[i] = 10.0 + float64(i)*0.5 + math.Sin(float64(i))*0.4
	}
	snap, ok, err := ch.Warmup(h.Key(), makeDailyBars(dates, closes))
	if err != nil || !ok || !snap.Ready() {
		t.Fatalf("expected all 16 indicators ready after 20 bars: ok=%v ready=%v err=%v snap=%+v", ok, snap.Ready(), err, snap)
	}
	if _, ok := snap.Values["rsi"]; !ok || !snap.Values["atr"].Ready || !snap.Values["atrp"].Ready || !snap.Values["cci"].Ready {
		t.Fatalf("missing scalar values: %+v", snap.Values)
	}
	if !snap.BOLL["boll"].Ready || !snap.STOCH["stoch"].Ready || !snap.ADX["adx"].Ready ||
		!snap.Keltner["kc"].Ready || !snap.SuperTrend["st"].Ready || !snap.Custom["custom"].Ready {
		t.Fatalf("expected all multi-value indicators ready: %+v", snap)
	}

	// Mutating returned Snapshot.Custom map must not affect internal cached snapshot.
	snap.Custom["custom"].Values["sum"] = -999999
	fresh, _ := ch.Latest(h.Key())
	if fresh.Custom["custom"].Values["sum"] == -999999 {
		t.Fatal("Snapshot.Clone did not deep-copy Custom.Values")
	}
}

func TestDedupLateAndSymbolIsolation(t *testing.T) {
	ch := NewChain()
	h1, _ := ch.RegisterSeries("SSE.ETF.510300", "d1")
	h2, _ := ch.RegisterSeries("SSE.ETF.510050", "d1")
	h3, _ := ch.RegisterSeries("SSE.ETF.510300-", "d1")
	_ = h1.BindSMA("sma2", 2)
	_ = h2.BindSMA("sma2", 2)
	_ = h3.BindSMA("sma2", 2)
	k1, k2, k1qfq := h1.Key(), h2.Key(), h3.Key()

	_, _, _ = ch.OnBar(k1, cta.Bar{Date: 20240102, Close: 100})
	_, _, _ = ch.OnBar(k1, cta.Bar{Date: 20240103, Close: 110})

	// Duplicate
	_, st, err := ch.OnBar(k1, cta.Bar{Date: 20240103, Close: 999})
	if err != nil || st != StatusDuplicate {
		t.Fatalf("expected duplicate, got %v err=%v", st, err)
	}
	// Late
	_, st, err = ch.OnBar(k1, cta.Bar{Date: 20240101, Close: 1})
	if err != nil || st != StatusLate {
		t.Fatalf("expected late drop, got %v err=%v", st, err)
	}
	// Isolated symbols & adjustment suffixes must not contaminate k1
	_, _, _ = ch.OnBar(k2, cta.Bar{Date: 20240102, Close: 2})
	_, _, _ = ch.OnBar(k2, cta.Bar{Date: 20240103, Close: 4})
	_, _, _ = ch.OnBar(k1qfq, cta.Bar{Date: 20240102, Close: 50})
	_, _, _ = ch.OnBar(k1qfq, cta.Bar{Date: 20240103, Close: 60})

	s1, _ := ch.Latest(k1)
	s2, _ := ch.Latest(k2)
	s3, _ := ch.Latest(k1qfq)
	if math.Abs(s1.SMA["sma2"].Value-105) > 1e-12 {
		t.Fatalf("k1 contaminated: %+v", s1.SMA)
	}
	if math.Abs(s2.SMA["sma2"].Value-3) > 1e-12 {
		t.Fatalf("k2 wrong: %+v", s2.SMA)
	}
	if math.Abs(s3.SMA["sma2"].Value-55) > 1e-12 {
		t.Fatalf("k1qfq wrong: %+v", s3.SMA)
	}
	stats := ch.Stats()
	if stats.Duplicates != 1 || stats.LateDropped != 1 {
		t.Fatalf("unexpected stats: %+v", stats)
	}
}

func TestZeroThirdPartyImportsInPublicIndicatorPkg(t *testing.T) {
	out, err := exec.Command("go", "list", "-f", "{{.Imports}}", ".").Output()
	if err != nil {
		t.Skipf("go list unavailable: %v", err)
	}
	s := string(out)
	if strings.Contains(s, "github.com/c9s/bbgo") || strings.Contains(s, "ta-lib.github.io/go") {
		t.Fatalf("pkg/indicator must not directly import third-party indicator packages: %s", s)
	}
}

type fakeCtx struct {
	bars  []cta.Bar
	calls int
}

func (f *fakeCtx) Handle() uint64                                            { return 1 }
func (f *fakeCtx) Mode() cta.RunMode                                         { return cta.ModeBacktest }
func (f *fakeCtx) RegisterMainBars(string, string, uint32) ([]cta.Bar, error) { return nil, nil }
func (f *fakeCtx) GetBars(string, string, uint32) ([]cta.Bar, error)         { f.calls++; return f.bars, nil }
func (f *fakeCtx) GetTicks(string, uint32) ([]cta.Tick, error)               { return nil, nil }
func (f *fakeCtx) SubTicks(string) error                                     { return nil }
func (f *fakeCtx) GetPosition(string, bool, string) float64                  { return 0 }
func (f *fakeCtx) GetAllPositions() map[string]float64                       { return nil }
func (f *fakeCtx) GetPositionAvgPx(string) float64                           { return 0 }
func (f *fakeCtx) GetPositionProfit(string) float64                          { return 0 }
func (f *fakeCtx) GetDetailEnterTime(string, string) uint64                  { return 0 }
func (f *fakeCtx) GetDetailCost(string, string) float64                      { return 0 }
func (f *fakeCtx) GetDetailProfit(string, string, int) float64               { return 0 }
func (f *fakeCtx) GetFirstEnterTime(string) uint64                           { return 0 }
func (f *fakeCtx) GetLastEnterTime(string) uint64                            { return 0 }
func (f *fakeCtx) GetLastExitTime(string) uint64                             { return 0 }
func (f *fakeCtx) GetLastEnterPrice(string) float64                          { return 0 }
func (f *fakeCtx) GetLastEnterTag(string) string                             { return "" }
func (f *fakeCtx) GetFundData(int) float64                                   { return 0 }
func (f *fakeCtx) GetPrice(string) float64                                   { return 0 }
func (f *fakeCtx) GetDayPrice(string, int) float64                           { return 0 }
func (f *fakeCtx) GetRawStdCode(s string) string                             { return s }
func (f *fakeCtx) GetDate() uint32                                           { return 0 }
func (f *fakeCtx) GetTime() uint32                                           { return 0 }
func (f *fakeCtx) GetTradingDate() uint32                                    { return 0 }
func (f *fakeCtx) SetTargetPosition(string, float64, string) error           { return nil }
func (f *fakeCtx) EnterLong(string, float64, string, float64, float64) error { return nil }
func (f *fakeCtx) ExitLong(string, float64, string, float64, float64) error  { return nil }
func (f *fakeCtx) EnterShort(string, float64, string, float64, float64) error { return nil }
func (f *fakeCtx) ExitShort(string, float64, string, float64, float64) error  { return nil }
func (f *fakeCtx) SetChartKline(string, string)                              {}
func (f *fakeCtx) AddChartMark(float64, string, string)                      {}
func (f *fakeCtx) RegisterIndex(string, uint32)                              {}
func (f *fakeCtx) RegisterIndexLine(string, string, uint32) bool             { return true }
func (f *fakeCtx) AddIndexBaseline(string, string, float64) bool             { return true }
func (f *fakeCtx) SetIndexValue(string, string, float64) bool                { return true }
func (f *fakeCtx) Log(cta.LogLevel, string)                                  {}
func (f *fakeCtx) LoadUserData(string, string) string                        { return "" }
func (f *fakeCtx) SaveUserData(string, string)                               {}

func TestEnsureBarSingleBackfillThenSkip(t *testing.T) {
	ch := NewChain()
	h, _ := ch.RegisterSeries("SSE.ETF.510300", "d1")
	_ = h.BindSMA("sma2", 2)
	key := h.Key()
	_, _, _ = ch.Warmup(key, makeDailyBars([]uint32{20240101, 20240102}, []float64{10, 12}))

	// Missing bar 20240103: GetBars returns only 20240102 -> exactly 1 backfill attempt, then skipped.
	fctx := &fakeCtx{bars: makeDailyBars([]uint32{20240102}, []float64{12})}
	_, st, err := ch.EnsureBarAndSnapshot(fctx, key, 20240103, 1500)
	if err != nil || st != StatusSkippedMissing || fctx.calls != 1 {
		t.Fatalf("expected single backfill skip, st=%v calls=%d err=%v", st, fctx.calls, err)
	}

	// Bar 20240103 now available locally -> recovered on 1 query.
	fctx2 := &fakeCtx{bars: makeDailyBars([]uint32{20240102, 20240103}, []float64{12, 14})}
	snap, st, err := ch.EnsureBarAndSnapshot(fctx2, key, 20240103, 1500)
	if err != nil || st != StatusAccepted || fctx2.calls != 1 || math.Abs(snap.SMA["sma2"].Value-13) > 1e-12 {
		t.Fatalf("expected backfill hit, st=%v calls=%d snap=%+v err=%v", st, fctx2.calls, snap, err)
	}
}

func TestBindTALibSingleAndMultiOutput(t *testing.T) {
	ch := NewChain()
	h, err := ch.RegisterSeries("SSE.ETF.510300", "d1")
	if err != nil {
		t.Fatal(err)
	}
	if err := h.BindTALib("wma3", "WMA", map[string]any{"timeperiod": 3}); err != nil {
		t.Fatal(err)
	}
	if err := h.BindTALibWithPrice("wma3_hlc3", "WMA", "hlc3", map[string]any{"timeperiod": 3}); err != nil {
		t.Fatal(err)
	}
	if err := h.BindTALib("aroon3", "AROON", map[string]any{"timeperiod": 3}); err != nil {
		t.Fatal(err)
	}
	bars := makeDailyBars([]uint32{20240101, 20240102, 20240103, 20240104}, []float64{10, 11, 12, 13})
	for i := range bars {
		bars[i].High = bars[i].Close + 0.5
		bars[i].Low = bars[i].Close - 0.5
	}
	snap, ok, err := ch.Warmup(h.Key(), bars)
	if err != nil || !ok || !snap.AllReady {
		t.Fatalf("expected ready warmup snap, ok=%v err=%v snap=%+v", ok, err, snap)
	}
	if !snap.Values["wma3"].Ready || !snap.Values["wma3_hlc3"].Ready {
		t.Fatalf("expected single-output generic values ready: %+v", snap.Values)
	}
	ar := snap.Multi["aroon3"]
	if !ar.Ready || len(ar.Fields) != 2 {
		t.Fatalf("expected multi-output aroon3 ready: %+v", ar)
	}
	// Mutating returned snapshot map must not contaminate stored latest snapshot.
	ar.Fields["aroonup"] = -999
	latest, _ := ch.Latest(h.Key())
	if latest.Multi["aroon3"].Fields["aroonup"] == -999 {
		t.Fatalf("expected deep-cloned Multi snapshot")
	}
}
