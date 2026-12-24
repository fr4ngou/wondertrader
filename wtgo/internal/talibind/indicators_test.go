package talibind

import (
	"math"
	"runtime"
	"testing"

	talib "ta-lib.github.io/go"
)

// 45 independent hardcoded literal closes — identical to Python test_cta_talib_stream_indicators.py.
var literalCloses = []float64{
	3.512, 3.528, 3.504, 3.541, 3.569, 3.553, 3.588, 3.602, 3.575, 3.619,
	3.644, 3.621, 3.658, 3.683, 3.662, 3.697, 3.715, 3.689, 3.732, 3.758,
	3.741, 3.776, 3.794, 3.768, 3.811, 3.835, 3.809, 3.847, 3.872, 3.851,
	3.889, 3.914, 3.896, 3.927, 3.953, 3.938, 3.961, 3.944, 3.919, 3.902,
	3.926, 3.958, 3.979, 3.965, 4.001,
}

func makeBars(closes []float64) ([]BarInput, []float64, []float64, []float64, []float64) {
	bars := make([]BarInput, len(closes))
	h := make([]float64, len(closes))
	l := make([]float64, len(closes))
	c := make([]float64, len(closes))
	v := make([]float64, len(closes))
	for i, cl := range closes {
		hi := cl + 0.015 + float64(i%3)*0.004
		lo := cl - 0.012 - float64(i%4)*0.003
		vol := 1000.0 + float64(i*37)
		bars[i] = BarInput{Open: cl - 0.003, High: hi, Low: lo, Close: cl, Volume: vol}
		h[i], l[i], c[i], v[i] = hi, lo, cl, vol
	}
	return bars, h, l, c, v
}

func TestAll15IndicatorsMatchBatchTALib(t *testing.T) {
	bars, h, l, c, _ := makeBars(literalCloses)
	n := len(c)
	core := talib.NewCore()

	sma, err := NewSMA(10)
	if err != nil {
		t.Fatal(err)
	}
	ema, err := NewEMA(10)
	if err != nil {
		t.Fatal(err)
	}
	macd, err := NewMACD(12, 26, 9)
	if err != nil {
		t.Fatal(err)
	}
	rsi, err := NewRSI(14)
	if err != nil {
		t.Fatal(err)
	}
	rma, err := NewRMA(10)
	if err != nil {
		t.Fatal(err)
	}
	smma, err := NewSMMA(10)
	if err != nil {
		t.Fatal(err)
	}
	sd, err := NewStdDev(10)
	if err != nil {
		t.Fatal(err)
	}
	cci, err := NewCCI(14)
	if err != nil {
		t.Fatal(err)
	}
	atr, err := NewATR(14)
	if err != nil {
		t.Fatal(err)
	}
	atrp, err := NewATRP(14)
	if err != nil {
		t.Fatal(err)
	}
	boll, err := NewBOLL(10, 2.0)
	if err != nil {
		t.Fatal(err)
	}
	stoch, err := NewSTOCH(14, 3)
	if err != nil {
		t.Fatal(err)
	}
	adx, err := NewADX(14)
	if err != nil {
		t.Fatal(err)
	}
	kc, err := NewKeltner(10, 10, 2.0)
	if err != nil {
		t.Fatal(err)
	}
	st, err := NewSuperTrend(10, 3.0)
	if err != nil {
		t.Fatal(err)
	}

	for _, b := range bars {
		sma.Push(b.Close)
		ema.Push(b.Close)
		macd.Push(b.Close)
		rsi.Push(b.Close)
		rma.Push(b.Close)
		smma.Push(b.Close)
		sd.Push(b.Close)
		cci.PushBar(b)
		atr.PushBar(b)
		atrp.PushBar(b)
		boll.Push(b.Close)
		stoch.PushBar(b)
		adx.PushBar(b)
		kc.PushBar(b)
		st.PushBar(b)
	}

	if !sma.Ready() || !ema.Ready() || !macd.Ready() || !rsi.Ready() || !rma.Ready() ||
		!smma.Ready() || !sd.Ready() || !cci.Ready() || !atr.Ready() || !atrp.Ready() ||
		!boll.Ready() || !stoch.Ready() || !adx.Ready() || !kc.Ready() || !st.Ready() {
		t.Fatalf("expected all 15 indicators ready after %d bars", n)
	}

	// Compare last value against TA-Lib batch Core API (<= 1e-12)
	out := make([]float64, n)
	out2 := make([]float64, n)
	out3 := make([]float64, n)

	r, _ := core.SMA(0, n-1, c, 10, out)
	if math.Abs(sma.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("SMA mismatch: stream=%v batch=%v", sma.Value(), out[r.NBElement-1])
	}
	r, _ = core.EMA(0, n-1, c, 10, out)
	if math.Abs(ema.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("EMA mismatch: stream=%v batch=%v", ema.Value(), out[r.NBElement-1])
	}
	r, _ = core.MACD(0, n-1, c, 12, 26, 9, out, out2, out3)
	mv := macd.Value()
	if math.Abs(mv.DIF-out[r.NBElement-1]) > 1e-12 ||
		math.Abs(mv.Signal-out2[r.NBElement-1]) > 1e-12 ||
		math.Abs(mv.Hist-out3[r.NBElement-1]) > 1e-12 {
		t.Fatalf("MACD mismatch: stream=%+v batch=(%v,%v,%v)", mv, out[r.NBElement-1], out2[r.NBElement-1], out3[r.NBElement-1])
	}
	r, _ = core.RSI(0, n-1, c, 14, out)
	if math.Abs(rsi.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("RSI mismatch: stream=%v batch=%v", rsi.Value(), out[r.NBElement-1])
	}
	r, _ = core.RMA(0, n-1, c, 10, out)
	if math.Abs(rma.Value()-out[r.NBElement-1]) > 1e-12 || math.Abs(smma.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("RMA/SMMA mismatch: rma=%v smma=%v batch=%v", rma.Value(), smma.Value(), out[r.NBElement-1])
	}
	r, _ = core.STDDEV(0, n-1, c, 10, 1.0, out)
	if math.Abs(sd.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("StdDev mismatch: stream=%v batch=%v", sd.Value(), out[r.NBElement-1])
	}
	r, _ = core.CCI(0, n-1, h, l, c, 14, out)
	if math.Abs(cci.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("CCI mismatch: stream=%v batch=%v", cci.Value(), out[r.NBElement-1])
	}
	r, _ = core.ATR(0, n-1, h, l, c, 14, out)
	if math.Abs(atr.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("ATR mismatch: stream=%v batch=%v", atr.Value(), out[r.NBElement-1])
	}
	r, _ = core.NATR(0, n-1, h, l, c, 14, out)
	if math.Abs(atrp.Value()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("ATRP/NATR mismatch: stream=%v batch=%v", atrp.Value(), out[r.NBElement-1])
	}
	r, _ = core.BBANDS(0, n-1, c, 10, 2.0, 2.0, talib.MATypeSMA, out, out2, out3)
	bv := boll.Value()
	if math.Abs(bv.Upper-out[r.NBElement-1]) > 1e-12 ||
		math.Abs(bv.Middle-out2[r.NBElement-1]) > 1e-12 ||
		math.Abs(bv.Lower-out3[r.NBElement-1]) > 1e-12 {
		t.Fatalf("BOLL mismatch: %+v", bv)
	}
	r, _ = core.STOCH(0, n-1, h, l, c, 14, 1, talib.MATypeSMA, 3, talib.MATypeSMA, out, out2)
	sv := stoch.Value()
	if math.Abs(sv.K-out[r.NBElement-1]) > 1e-12 || math.Abs(sv.D-out2[r.NBElement-1]) > 1e-12 {
		t.Fatalf("STOCH mismatch: %+v", sv)
	}
	r, _ = core.ADX(0, n-1, h, l, c, 14, out)
	if math.Abs(adx.Value().ADX-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("ADX mismatch: %+v vs %v", adx.Value(), out[r.NBElement-1])
	}
	r, _ = core.KC(0, n-1, h, l, c, 10, 10, 2.0, out, out2, out3)
	kv := kc.Value()
	if math.Abs(kv.Upper-out[r.NBElement-1]) > 1e-12 ||
		math.Abs(kv.Middle-out2[r.NBElement-1]) > 1e-12 ||
		math.Abs(kv.Lower-out3[r.NBElement-1]) > 1e-12 {
		t.Fatalf("Keltner mismatch: %+v", kv)
	}
	outTrend := make([]int32, n)
	r, _ = core.SUPERTREND(0, n-1, h, l, c, 10, 3.0, out, outTrend)
	stv := st.Value()
	if math.Abs(stv.Value-out[r.NBElement-1]) > 1e-12 || stv.Direction != int(outTrend[r.NBElement-1]) {
		t.Fatalf("SuperTrend mismatch: %+v vs (%v,%v)", stv, out[r.NBElement-1], outTrend[r.NBElement-1])
	}
}

func TestGenericTALibStream(t *testing.T) {
	bars, h, l, c, v := makeBars(literalCloses)
	n := len(c)
	core := talib.NewCore()

	// Single-output: WMA(10)
	wma, err := NewGeneric("WMA", "", map[string]any{"timeperiod": 10})
	if err != nil {
		t.Fatal(err)
	}
	// Multi-input single-output: MFI(14)
	mfi, err := NewGeneric("MFI", "", map[string]any{"timeperiod": 14})
	if err != nil {
		t.Fatal(err)
	}
	// Multi-output: AROON(14)
	aroon, err := NewGeneric("AROON", "", map[string]any{"timeperiod": 14})
	if err != nil {
		t.Fatal(err)
	}
	// Invalid param rejected upfront
	if _, err := NewGeneric("WMA", "", map[string]any{"badparam": 5}); err == nil {
		t.Fatal("expected error for unknown parameter")
	}
	if _, err := NewGeneric("NOT_A_FUNC", "", nil); err == nil {
		t.Fatal("expected error for unknown function")
	}

	var aroonVals map[string]float64
	for _, b := range bars {
		wma.PushBar(b)
		mfi.PushBar(b)
		aroonVals = aroon.PushBar(b)
	}
	if !wma.Ready() || !mfi.Ready() || !aroon.Ready() {
		t.Fatalf("expected generic streams ready: wma=%v mfi=%v aroon=%v", wma.Ready(), mfi.Ready(), aroon.Ready())
	}

	out := make([]float64, n)
	out2 := make([]float64, n)
	r, _ := core.WMA(0, n-1, c, 10, out)
	if math.Abs(wma.SingleValue()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("WMA mismatch: %v vs %v", wma.SingleValue(), out[r.NBElement-1])
	}
	r, _ = core.MFI(0, n-1, h, l, c, v, 14, out)
	if math.Abs(mfi.SingleValue()-out[r.NBElement-1]) > 1e-12 {
		t.Fatalf("MFI mismatch: %v vs %v", mfi.SingleValue(), out[r.NBElement-1])
	}
	r, _ = core.AROON(0, n-1, h, l, 14, out, out2)
	if math.Abs(aroonVals["aroondown"]-out[r.NBElement-1]) > 1e-12 ||
		math.Abs(aroonVals["aroonup"]-out2[r.NBElement-1]) > 1e-12 {
		t.Fatalf("AROON mismatch: %+v vs (%v,%v)", aroonVals, out[r.NBElement-1], out2[r.NBElement-1])
	}
}

func TestNaNInfDoesNotPoisonStream(t *testing.T) {
	ema, err := NewEMA(5)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 10; i++ {
		ema.Push(10.0 + float64(i)*0.1)
	}
	if !ema.Ready() {
		t.Fatal("expected ready")
	}
	ema.Push(math.NaN())
	if ema.Ready() {
		t.Fatal("expected not ready on NaN turn")
	}
	ema.Push(11.0)
	if !ema.Ready() || !isFinite(ema.Value()) {
		t.Fatalf("expected recovery after NaN, got ready=%v val=%v", ema.Ready(), ema.Value())
	}
}

func TestTALibLongRunningMemory(t *testing.T) {
	sma, _ := NewSMA(20)
	ema, _ := NewEMA(20)
	macd, _ := NewMACD(12, 26, 9)
	atr, _ := NewATR(14)

	// Warmup 10k bars
	for i := 0; i < 10_000; i++ {
		px := 100.0 + math.Sin(float64(i)*0.01)*5.0
		b := BarInput{Open: px, High: px + 0.5, Low: px - 0.5, Close: px, Volume: 1000}
		sma.Push(px)
		ema.Push(px)
		macd.Push(px)
		atr.PushBar(b)
	}
	runtime.GC()
	var m1 runtime.MemStats
	runtime.ReadMemStats(&m1)

	const totalBars = 250_000
	for i := 0; i < totalBars; i++ {
		px := 100.0 + math.Sin(float64(i)*0.01)*5.0
		b := BarInput{Open: px, High: px + 0.5, Low: px - 0.5, Close: px, Volume: 1000}
		sma.Push(px)
		ema.Push(px)
		macd.Push(px)
		atr.PushBar(b)
	}
	runtime.GC()
	var m2 runtime.MemStats
	runtime.ReadMemStats(&m2)

	delta := int64(m2.HeapAlloc) - int64(m1.HeapAlloc)
	t.Logf("250k bars TA-Lib stream HeapAlloc delta = %d bytes", delta)
	if delta > 2*1024*1024 {
		t.Fatalf("unexpected heap growth over 250k bars: %d bytes", delta)
	}
}

func TestGenericRejectDualRealAndEdgeGuards(t *testing.T) {
	// Dual InputReal functions must be rejected.
	for _, fn := range []string{"ADD", "SUB", "MULT", "DIV", "BETA", "CORREL", "MAVP"} {
		if _, err := NewGeneric(fn, "", nil); err == nil {
			t.Fatalf("expected dual InputReal function %q to be rejected", fn)
		}
	}
	// 1-Real + 1-Volume functions (OBV, VWMA) must remain accepted.
	for _, fn := range []string{"OBV", "VWMA"} {
		if _, err := NewGeneric(fn, "", nil); err != nil {
			t.Fatalf("expected %q to be accepted, got: %v", fn, err)
		}
	}

	// Duplicate aliased parameter keys must be rejected deterministically.
	if _, err := NewGeneric("WMA", "", map[string]any{"timeperiod": 5, "optInTimePeriod": 10}); err == nil {
		t.Fatal("expected duplicate aliased parameters to be rejected")
	}

	// int32 overflow and math.MinInt32 sentinel must be rejected in toIntArg.
	if _, err := NewGeneric("WMA", "", map[string]any{"timeperiod": int64(math.MaxInt32) + 1}); err == nil {
		t.Fatal("expected int32 overflow param to be rejected")
	}
	if _, err := NewGeneric("WMA", "", map[string]any{"timeperiod": math.MinInt32}); err == nil {
		t.Fatal("expected math.MinInt32 sentinel param to be rejected")
	}

	// SingleValue() must return NaN before opened and on non-finite turns.
	wma, err := NewGeneric("WMA", "", map[string]any{"timeperiod": 3})
	if err != nil {
		t.Fatal(err)
	}
	if !math.IsNaN(wma.SingleValue()) {
		t.Fatalf("expected NaN before opened, got %v", wma.SingleValue())
	}
	for i := 0; i < 3; i++ {
		wma.PushBar(BarInput{Close: float64(10 + i)})
	}
	if !wma.Ready() || math.IsNaN(wma.SingleValue()) {
		t.Fatalf("expected ready finite SingleValue, got ready=%v val=%v", wma.Ready(), wma.SingleValue())
	}
	wma.PushBar(BarInput{Close: math.NaN()})
	if wma.Ready() || !math.IsNaN(wma.SingleValue()) {
		t.Fatalf("expected NaN SingleValue on non-finite turn, got ready=%v val=%v", wma.Ready(), wma.SingleValue())
	}

	// Open() succeeding with non-finite initial output must still commit opened=true and clear bufs.
	ln, err := NewGeneric("LN", "", nil)
	if err != nil {
		t.Fatal(err)
	}
	ln.PushBar(BarInput{Close: 0.0}) // LN(0) = -Inf (non-finite)
	if !ln.opened || ln.bufs != nil {
		t.Fatalf("expected opened=true and bufs=nil even when Open() returns non-finite output (opened=%v bufs=%v)", ln.opened, ln.bufs)
	}
	if ln.Ready() || !math.IsNaN(ln.SingleValue()) {
		t.Fatalf("expected not ready and NaN SingleValue on -Inf output")
	}
	ln.PushBar(BarInput{Close: math.E})
	if !ln.Ready() || math.Abs(ln.SingleValue()-1.0) > 1e-12 {
		t.Fatalf("expected recovery after non-finite Open(), got ready=%v val=%v", ln.Ready(), ln.SingleValue())
	}
}

func TestIndicatorsRejectMinInt32AndBOLLReady(t *testing.T) {
	if _, err := NewSMA(math.MinInt32); err == nil {
		t.Fatal("expected NewSMA(MinInt32) rejected")
	}
	if _, err := NewEMA(math.MinInt32); err == nil {
		t.Fatal("expected NewEMA(MinInt32) rejected")
	}
	if _, err := NewRSI(math.MinInt32); err == nil {
		t.Fatal("expected NewRSI(MinInt32) rejected")
	}
	if _, err := NewRMA(math.MinInt32); err == nil {
		t.Fatal("expected NewRMA(MinInt32) rejected")
	}
	if _, err := NewStdDev(math.MinInt32); err == nil {
		t.Fatal("expected NewStdDev(MinInt32) rejected")
	}
	if _, err := NewCCI(math.MinInt32); err == nil {
		t.Fatal("expected NewCCI(MinInt32) rejected")
	}
	if _, err := NewATR(math.MinInt32); err == nil {
		t.Fatal("expected NewATR(MinInt32) rejected")
	}
	if _, err := NewATRP(math.MinInt32); err == nil {
		t.Fatal("expected NewATRP(MinInt32) rejected")
	}
	if _, err := NewBOLL(math.MinInt32, 2.0); err == nil {
		t.Fatal("expected NewBOLL(MinInt32) rejected")
	}
	if _, err := NewSTOCH(math.MinInt32, 3); err == nil {
		t.Fatal("expected NewSTOCH(MinInt32, 3) rejected")
	}
	if _, err := NewADX(math.MinInt32); err == nil {
		t.Fatal("expected NewADX(MinInt32) rejected")
	}
	if _, err := NewKeltner(math.MinInt32, 10, 2.0); err == nil {
		t.Fatal("expected NewKeltner(MinInt32, 10) rejected")
	}
	if _, err := NewSuperTrend(math.MinInt32, 3.0); err == nil {
		t.Fatal("expected NewSuperTrend(MinInt32) rejected")
	}

	// BOLL.Ready() must check StdDev and Width finiteness.
	b, err := NewBOLL(5, 2.0)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 6; i++ {
		b.Push(10.0 + float64(i)*0.1)
	}
	if !b.Ready() {
		t.Fatal("expected BOLL ready")
	}
	b.val.StdDev = math.NaN()
	if b.Ready() {
		t.Fatal("expected BOLL not ready when StdDev is NaN")
	}
	b.val.StdDev = 0.1
	b.val.Width = math.Inf(1)
	if b.Ready() {
		t.Fatal("expected BOLL not ready when Width is Inf")
	}
}
