package screener

import (
	"encoding/json"
	"math"
	"strings"
	"testing"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/sel"
	"wondertrader/wtgo/pkg/wtdtservo"
)

var (
	_ BarContext = (cta.Context)(nil)
	_ BarContext = (sel.Context)(nil)
	_ BarContext = (hft.Context)(nil)
	_ BarContext = (*wtdtservo.Context)(nil)
	_ BarContext = (*wtdtservo.StaticContext)(nil)
)

func makeBars(closes, highs, opens, vols, moneys []float64, startDate uint32) []cta.Bar {
	n := len(closes)
	bars := make([]cta.Bar, n)
	for i := 0; i < n; i++ {
		o := closes[i]
		if opens != nil {
			o = opens[i]
		}
		h := closes[i]
		if highs != nil {
			h = highs[i]
		}
		v := 1000.0
		if vols != nil {
			v = vols[i]
		}
		m := 0.0
		if moneys != nil {
			m = moneys[i]
		}
		bars[i] = cta.Bar{
			Date:   startDate + uint32(i),
			Open:   o,
			High:   h,
			Low:    math.Min(o, closes[i]),
			Close:  closes[i],
			Volume: v,
			Money:  m,
		}
	}
	return bars
}

func TestRegistryAndParams(t *testing.T) {
	infos := List()
	if len(infos) < 6 {
		t.Fatalf("expected at least 6 builtin screeners, got %d", len(infos))
	}
	for i := 1; i < len(infos); i++ {
		if infos[i-1].Name >= infos[i].Name {
			t.Fatalf("List() not strictly sorted: %v", infos)
		}
	}
	if err := Register(nil); err == nil {
		t.Fatal("expected error registering nil screener")
	}
	dup, ok := Get("TURTLE_TRADE")
	if !ok {
		t.Fatal("expected turtle_trade screener lookup to be case-insensitive")
	}
	if err := Register(dup); err == nil {
		t.Fatal("expected duplicate registration error")
	}

	params := map[string]any{
		"f64": float64(12.5),
		"i":   7,
		"i64": int64(9),
		"u":   uint(11),
		"num": json.Number("42"),
		"nf":  json.Number("3.14"),
		"nan": math.NaN(),
		"inf": math.Inf(1),
		"str": " qfq ",
	}
	if got := ParamInt(params, "f64", -1); got != 12 {
		t.Fatalf("ParamInt(f64)=%d", got)
	}
	if got := ParamInt(params, "i", -1); got != 7 {
		t.Fatalf("ParamInt(i)=%d", got)
	}
	if got := ParamInt(params, "i64", -1); got != 9 {
		t.Fatalf("ParamInt(i64)=%d", got)
	}
	if got := ParamInt(params, "u", -1); got != 11 {
		t.Fatalf("ParamInt(u)=%d", got)
	}
	if got := ParamInt(params, "num", -1); got != 42 {
		t.Fatalf("ParamInt(num)=%d", got)
	}
	if got := ParamInt(params, "nan", 99); got != 99 {
		t.Fatalf("ParamInt(nan)=%d", got)
	}
	if got := ParamFloat(params, "nf", -1); math.Abs(got-3.14) > 1e-9 {
		t.Fatalf("ParamFloat(nf)=%v", got)
	}
	if got := ParamFloat(params, "inf", 88); got != 88 {
		t.Fatalf("ParamFloat(inf)=%v", got)
	}
	if got := ParamFloat(params, "i64", -1); got != 9 {
		t.Fatalf("ParamFloat(i64)=%v", got)
	}
	if got := ParamFloat(params, "u", -1); got != 11 {
		t.Fatalf("ParamFloat(u)=%v", got)
	}
	if got := ParamString(params, "str", "def"); got != "qfq" {
		t.Fatalf("ParamString(str)=%q", got)
	}
	if got := ParamString(params, "missing", "def"); got != "def" {
		t.Fatalf("ParamString(missing)=%q", got)
	}
}

func TestFormatCode(t *testing.T) {
	cases := []struct {
		code   string
		adjust string
		want   string
		err    bool
	}{
		{"SSE.ETF.510300", "", "SSE.ETF.510300+", false},
		{"SSE.ETF.510300-", "hfq", "SSE.ETF.510300+", false},
		{"SSE.ETF.510300+", "qfq", "SSE.ETF.510300-", false},
		{"SSE.ETF.510300+", "none", "SSE.ETF.510300", false},
		{"SSE.ETF.510300", "bad", "", true},
		{"", "hfq", "", true},
	}
	for _, tc := range cases {
		got, err := FormatCode(tc.code, tc.adjust)
		if tc.err {
			if err == nil {
				t.Fatalf("FormatCode(%q, %q) expected error, got %q", tc.code, tc.adjust, got)
			}
			continue
		}
		if err != nil || got != tc.want {
			t.Fatalf("FormatCode(%q, %q) = (%q, %v), want %q", tc.code, tc.adjust, got, err, tc.want)
		}
	}
}

func TestExcludeCurrentDayAndNaNFiltering(t *testing.T) {
	var seenCount uint32
	ctx := wtdtservo.New("", "", "", 20250105, 202501051500)
	ctx.FetchFn = func(stdCode, period string, count uint32, endTime uint64) ([]cta.Bar, error) {
			seenCount = count
			if stdCode != "SSE.STK.600000+" || period != "d1" || endTime != 202501051500 {
				t.Fatalf("unexpected args: code=%s period=%s endTime=%d", stdCode, period, endTime)
			}
			return []cta.Bar{
				{Date: 20250101, Open: 10, High: 11, Low: 9, Close: 10.5, Volume: 100, Money: 1000},
				{Date: 20250102, Open: math.NaN(), High: 11, Low: 9, Close: 10.5, Volume: 100, Money: 1000},
				{Date: 20250103, Open: 10.5, High: 11.5, Low: 10, Close: 11, Volume: math.Inf(1), Money: 1000},
				{Date: 20250104, Open: 11, High: 12, Low: 10.5, Close: 11.5, Volume: 120, Money: 1200},
				{Date: 20250105, Open: 11.5, High: 12.5, Low: 11, Close: 12, Volume: 130, Money: 1300},
			}, nil
		}

	bars, err := FetchBars(ctx, "SSE.STK.600000", 3, Options{ExcludeCurrentDay: true})
	if err != nil {
		t.Fatalf("FetchBars failed: %v", err)
	}
	if seenCount != 4 {
		t.Fatalf("expected requested count=4, got %d", seenCount)
	}
	if len(bars) != 2 {
		t.Fatalf("expected 2 clean bars after dropping NaN/Inf and today, got %d", len(bars))
	}
	if bars[0].Date != 20250101 || bars[1].Date != 20250104 {
		t.Fatalf("unexpected bar dates: %+v", bars)
	}
	if ctx.GetDate() != 20250105 {
		t.Fatalf("GetDate()=%d", ctx.GetDate())
	}

	// Minute bars with Date=0 and WT encoded RawTime=(YYYYMMDD-19900000)*10000+HHMM
	minCtx := wtdtservo.New("", "", "", 20250105, 0)
	minCtx.FetchFn = func(_, _ string, _ uint32, _ uint64) ([]cta.Bar, error) {
		return []cta.Bar{
			{Date: 0, RawTime: (20250104-19900000)*10000 + 1500, Open: 10, High: 11, Low: 9, Close: 10.5, Volume: 100},
			{Date: 0, RawTime: (20250105-19900000)*10000 + 1030, Open: 11, High: 12, Low: 10, Close: 11.5, Volume: 120},
		}, nil
	}
	minBars, err := FetchBars(minCtx, "SSE.STK.600000", 2, Options{Period: "m5", ExcludeCurrentDay: true})
	if err != nil {
		t.Fatalf("FetchBars minute failed: %v", err)
	}
	if len(minBars) != 1 || barTradeDate(minBars[0]) != 20250104 {
		t.Fatalf("expected only 20250104 minute bar, got %+v", minBars)
	}
}

func TestTurtleTradeScreener(t *testing.T) {
	// window=3 -> needs 4 bars
	passHigh := makeBars(
		[]float64{10, 10.5, 10.2, 11.0},
		[]float64{10.4, 10.8, 10.6, 11.2},
		[]float64{9.9, 10.1, 10.3, 10.4},
		[]float64{1000, 1000, 1000, 5000},
		[]float64{1e8, 1e8, 1e8, 3e8},
		20250101,
	)
	passLow := makeBars(
		[]float64{10, 10.5, 10.2, 11.0},
		[]float64{10.4, 10.8, 10.6, 11.2},
		[]float64{9.9, 10.1, 10.3, 10.4},
		[]float64{1000, 1000, 1000, 4000},
		[]float64{1e8, 1e8, 1e8, 2e8},
		20250101,
	)
	failTurnover := makeBars(
		[]float64{10, 10.5, 10.2, 11.0},
		[]float64{10.4, 10.8, 10.6, 11.2},
		[]float64{9.9, 10.1, 10.3, 10.4},
		[]float64{1000, 1000, 1000, 5000},
		[]float64{1e8, 1e8, 1e8, 5e7},
		20250101,
	)
	failRedBar := makeBars(
		[]float64{10, 10.5, 10.2, 11.0},
		[]float64{10.4, 10.8, 10.6, 11.5},
		[]float64{9.9, 10.1, 10.3, 11.2}, // open > close
		[]float64{1000, 1000, 1000, 5000},
		[]float64{1e8, 1e8, 1e8, 4e8},
		20250101,
	)
	failNoBreakout := makeBars(
		[]float64{10, 10.5, 10.2, 10.7},
		[]float64{10.4, 10.8, 10.6, 10.9},
		[]float64{9.9, 10.1, 10.3, 10.3},
		[]float64{1000, 1000, 1000, 5000},
		[]float64{1e8, 1e8, 1e8, 4e8},
		20250101,
	)

	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"A": passLow,
			"B": passHigh,
			"C": failTurnover,
			"D": failRedBar,
			"E": failNoBreakout,
		},
	}

	picks, err := Run("turtle_trade", ctx, []string{"A", "B", "C", "D", "E"}, Options{
		Params: map[string]any{"window": 3, "min_turnover": 1e8},
	})
	if err != nil {
		t.Fatalf("Run turtle_trade failed: %v", err)
	}
	if len(picks) != 2 || picks[0].Code != "B" || picks[1].Code != "A" {
		t.Fatalf("unexpected picks: %+v", picks)
	}
	if picks[0].Score != 3e8 || picks[1].Score != 2e8 {
		t.Fatalf("unexpected scores: %+v", picks)
	}

	// Zero Money with min_turnover=0 falls back to Volume for Score.
	zeroMoney := makeBars(
		[]float64{10, 10.5, 10.2, 11.0},
		[]float64{10.4, 10.8, 10.6, 11.2},
		[]float64{9.9, 10.1, 10.3, 10.4},
		[]float64{100, 100, 100, 7777},
		nil,
		20250101,
	)
	ctx2 := &wtdtservo.StaticContext{Bars: map[string][]cta.Bar{"Z+": zeroMoney}}
	picks2, err := Run("turtle_trade", ctx2, []string{"Z"}, Options{
		Params: map[string]any{"window": 3, "min_turnover": 0},
	})
	if err != nil || len(picks2) != 1 || picks2[0].Score != 7777 {
		t.Fatalf("expected volume fallback score 7777, got (%+v, %v)", picks2, err)
	}
}

func TestRPSBreakoutScreenerTieRankAndNearHigh(t *testing.T) {
	// period=2 -> needs 3 bars.
	// Returns:
	//   A: +10% (10 -> 11)   -> rank 1 -> 25
	//   B: +20% (10 -> 12)   -> tie rank (2+3)/2=2.5 -> 62.5
	//   C: +20% (10 -> 12)   -> tie rank (2+3)/2=2.5 -> 62.5
	//   D: +50% (10 -> 15)   -> rank 4 -> 100, but maxHigh=20 -> 15/20 = 0.75 < 0.90 (filtered)
	// Duplicate "A" in universe should not affect rank denominator (still 4).
	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"A": makeBars([]float64{10, 10.5, 11}, []float64{10, 10.6, 11}, nil, nil, nil, 20250101),
			"B": makeBars([]float64{10, 11, 12}, []float64{10, 11, 12}, nil, nil, nil, 20250101),
			"C": makeBars([]float64{10, 11, 12}, []float64{10, 11, 12}, nil, nil, nil, 20250101),
			"D": makeBars([]float64{10, 19, 15}, []float64{10, 20, 16}, nil, nil, nil, 20250101),
			"E": makeBars([]float64{0, 10, 12}, []float64{0, 10, 12}, nil, nil, nil, 20250101), // base <= 0 skipped
		},
	}

	// Duplicate/adjusted "A+" and "A-" must collapse to bare "A" and not affect rank denominator (still 4).
	picks, err := Run("rps_breakout", ctx, []string{"A+", "A-", "B+", "C-", "D", "E"}, Options{
		Params: map[string]any{"period": 2, "threshold": 60.0, "near_high_ratio": 0.90},
	})
	if err != nil {
		t.Fatalf("Run rps_breakout failed: %v", err)
	}
	if len(picks) != 2 || picks[0].Code != "B" || picks[1].Code != "C" {
		t.Fatalf("unexpected rps_breakout picks: %+v", picks)
	}
	if math.Abs(picks[0].Score-62.5) > 1e-9 || math.Abs(picks[1].Score-62.5) > 1e-9 {
		t.Fatalf("expected tie-rank score 62.5, got %v, %v", picks[0].Score, picks[1].Score)
	}
}

func TestMaVolumeScreener(t *testing.T) {
	// ma_window=3, vol_window=2 -> minBars=max(3, 3)=3
	pass := makeBars(
		[]float64{10, 10, 11},
		[]float64{10.5, 10.5, 11.2},
		[]float64{10, 10, 10.5},
		[]float64{100, 100, 200}, // ratio 2.0
		nil,
		20250101,
	)
	failVol := makeBars(
		[]float64{10, 10, 11},
		[]float64{10.5, 10.5, 11.2},
		[]float64{10, 10, 10.5},
		[]float64{100, 100, 140}, // ratio 1.4 < 1.5
		nil,
		20250101,
	)
	failSMA := makeBars(
		[]float64{12, 12, 11},
		[]float64{12, 12, 11.2},
		[]float64{12, 12, 10.5},
		[]float64{100, 100, 300},
		nil,
		20250101,
	)
	failRed := makeBars(
		[]float64{10, 10, 11},
		[]float64{10.5, 10.5, 11.5},
		[]float64{10, 10, 11.2}, // open > close
		[]float64{100, 100, 300},
		nil,
		20250101,
	)

	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"PASS":     pass,
			"FAIL_VOL": failVol,
			"FAIL_SMA": failSMA,
			"FAIL_RED": failRed,
		},
	}

	picks, err := Run("ma_volume", ctx, []string{"PASS", "FAIL_VOL", "FAIL_SMA", "FAIL_RED"}, Options{
		Params: map[string]any{"ma_window": 3, "vol_window": 2, "vol_mult": 1.5},
	})
	if err != nil {
		t.Fatalf("Run ma_volume failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "PASS" {
		t.Fatalf("unexpected picks: %+v", picks)
	}
	if math.Abs(picks[0].Score-2.0) > 1e-9 {
		t.Fatalf("expected vol ratio 2.0, got %v", picks[0].Score)
	}
}

func TestHighTightFlagScreener(t *testing.T) {
	if _, ok := Get("high_tight_flag"); !ok {
		t.Fatal("missing high_tight_flag screener")
	}
	opts := Options{
		Params: map[string]any{
			"momentum_window":         6,
			"consolidation_window":    3,
			"vol_window":              4,
			"min_momentum_ratio":      1.6,
			"max_consolidation_ratio": 1.15,
			"min_high_level_ratio":    0.8,
			"max_vol_ratio":           0.6,
		},
	}
	makeHTFBars := func(lows, highs, vols []float64) []cta.Bar {
		bars := make([]cta.Bar, len(lows))
		for i := range lows {
			c := (lows[i] + highs[i]) / 2
			bars[i] = cta.Bar{Date: 20250101 + uint32(i), Open: c, High: highs[i], Low: lows[i], Close: c, Volume: vols[i]}
		}
		return bars
	}
	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"PASS":        makeHTFBars([]float64{10, 12, 14, 15, 15, 15.2}, []float64{12, 15, 18, 16.5, 16.2, 16.0}, []float64{100, 100, 100, 100, 100, 50}),
			"FAIL_MOM":    makeHTFBars([]float64{10, 11, 12, 14, 14, 14.2}, []float64{11, 13, 15, 15, 15, 15}, []float64{100, 100, 100, 100, 100, 50}),
			"FAIL_CONSOL": makeHTFBars([]float64{10, 12, 14, 14.5, 15, 15}, []float64{12, 15, 18, 17.5, 16.2, 16.0}, []float64{100, 100, 100, 100, 100, 50}),
			"FAIL_LEVEL":  makeHTFBars([]float64{10, 12, 16, 15, 15, 15}, []float64{12, 15, 20, 16, 16, 16}, []float64{100, 100, 100, 100, 100, 50}),
			"FAIL_VOL":    makeHTFBars([]float64{10, 12, 14, 15, 15, 15.2}, []float64{12, 15, 18, 16.5, 16.2, 16.0}, []float64{100, 100, 100, 100, 100, 65}),
			"SHORT":       makeHTFBars([]float64{10, 12, 14, 15, 15}, []float64{12, 15, 18, 16.5, 16.2}, []float64{100, 100, 100, 100, 50}),
		},
	}
	picks, err := Run("high_tight_flag", ctx, []string{"PASS", "FAIL_MOM", "FAIL_CONSOL", "FAIL_LEVEL", "FAIL_VOL", "SHORT"}, opts)
	if err != nil {
		t.Fatalf("Run high_tight_flag failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "PASS" {
		t.Fatalf("unexpected picks: %+v", picks)
	}
	if math.Abs(picks[0].Score-1.8) > 1e-9 {
		t.Fatalf("expected momentum score 1.8, got %v", picks[0].Score)
	}
}

func TestLimitUpShakeoutScreener(t *testing.T) {
	if _, ok := Get("limit_up_shakeout"); !ok {
		t.Fatal("missing limit_up_shakeout screener")
	}
	makeBars3 := func(prev2C, prev1C, prev1V, open, close, low, vol float64) []cta.Bar {
		return []cta.Bar{
			{Date: 20250101, Open: prev2C, High: prev2C, Low: prev2C, Close: prev2C, Volume: 100},
			{Date: 20250102, Open: prev2C, High: prev1C, Low: prev2C, Close: prev1C, Volume: prev1V},
			{Date: 20250103, Open: open, High: math.Max(open, close), Low: low, Close: close, Volume: vol},
		}
	}
	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"PASS":       makeBars3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 250),
			"FAIL_NO_LU": makeBars3(10.0, 10.9, 100, 11.5, 11.2, 10.9, 250),
			"FAIL_BULL":  makeBars3(10.0, 11.0, 100, 11.1, 11.5, 11.0, 250),
			"FAIL_VOL":   makeBars3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 200),
			"FAIL_LOW":   makeBars3(10.0, 11.0, 100, 11.5, 11.2, 10.99, 250),
			"SHORT":      makeBars3(10.0, 11.0, 100, 11.5, 11.2, 11.0, 250)[:2],
		},
	}
	picks, err := Run("limit_up_shakeout", ctx, []string{"PASS", "FAIL_NO_LU", "FAIL_BULL", "FAIL_VOL", "FAIL_LOW", "SHORT"}, Options{})
	if err != nil {
		t.Fatalf("Run limit_up_shakeout failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "PASS" {
		t.Fatalf("unexpected picks: %+v", picks)
	}
	if math.Abs(picks[0].Score-2.5) > 1e-9 {
		t.Fatalf("expected vol ratio score 2.5, got %v", picks[0].Score)
	}
}

func TestUptrendLimitDownScreener(t *testing.T) {
	if _, ok := Get("uptrend_limit_down"); !ok {
		t.Fatal("missing uptrend_limit_down screener")
	}
	opts := Options{
		Params: map[string]any{
			"short_ma":         2,
			"long_ma":          4,
			"vol_window":       3,
			"limit_down_ratio": 0.905,
			"vol_mult":         2.0,
		},
	}
	ctx := &wtdtservo.StaticContext{
		Bars: map[string][]cta.Bar{
			"PASS":       makeBars([]float64{10, 10, 12, 12, 10.8}, nil, nil, []float64{100, 100, 100, 100, 1000}, nil, 20250101),
			"FAIL_TREND": makeBars([]float64{12, 12, 10, 10, 9.0}, nil, nil, []float64{100, 100, 100, 100, 1000}, nil, 20250101),
			"FAIL_DROP":  makeBars([]float64{10, 10, 12, 12, 11.0}, nil, nil, []float64{100, 100, 100, 100, 1000}, nil, 20250101),
			"FAIL_VOL":   makeBars([]float64{10, 10, 12, 12, 10.8}, nil, nil, []float64{100, 100, 100, 100, 400}, nil, 20250101),
			"SHORT":      makeBars([]float64{10, 10, 12, 10.8}, nil, nil, []float64{100, 100, 100, 1000}, nil, 20250101),
		},
	}
	picks, err := Run("uptrend_limit_down", ctx, []string{"PASS", "FAIL_TREND", "FAIL_DROP", "FAIL_VOL", "SHORT"}, opts)
	if err != nil {
		t.Fatalf("Run uptrend_limit_down failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "PASS" {
		t.Fatalf("unexpected picks: %+v", picks)
	}
	if math.Abs(picks[0].Score-2.5) > 1e-9 {
		t.Fatalf("expected vol ratio score 2.5, got %v", picks[0].Score)
	}
}

func TestRunPipeline(t *testing.T) {
	// A: passes turtle_trade (turnover 5e8) and ma_volume (ratio 2.0)
	// B: passes turtle_trade (turnover 9e8) and ma_volume (ratio 3.0)
	// C: passes turtle_trade (turnover 10e8) but fails ma_volume
	// Final ordering must follow final stage (ma_volume): B (3.0) before A (2.0), even though A/B had lower turnover.
	// TopN=1 must apply at the END, so intermediate stage shouldn't drop A/B because C had higher turnover.
	barA := makeBars(
		[]float64{10, 10.2, 10.1, 11.0},
		[]float64{10.3, 10.4, 10.3, 11.2},
		[]float64{10, 10.1, 10.0, 10.4},
		[]float64{100, 100, 100, 200},
		[]float64{1e8, 1e8, 1e8, 5e8},
		20250101,
	)
	barB := makeBars(
		[]float64{10, 10.2, 10.1, 11.0},
		[]float64{10.3, 10.4, 10.3, 11.2},
		[]float64{10, 10.1, 10.0, 10.4},
		[]float64{100, 100, 100, 300},
		[]float64{1e8, 1e8, 1e8, 9e8},
		20250101,
	)
	barC := makeBars(
		[]float64{10, 10.2, 10.1, 11.0},
		[]float64{10.3, 10.4, 10.3, 11.2},
		[]float64{10, 10.1, 10.0, 10.4},
		[]float64{100, 100, 100, 100}, // fails ma_volume
		[]float64{1e8, 1e8, 1e8, 10e8},
		20250101,
	)
	ctx := &wtdtservo.StaticContext{Bars: map[string][]cta.Bar{"A": barA, "B": barB, "C": barC}}

	picks, err := RunPipeline([]string{"turtle_trade", "ma_volume"}, ctx, []string{"A", "B", "C"}, Options{
		TopN: 1,
		Params: map[string]any{
			"window":       3,
			"min_turnover": 1e8,
			"ma_window":    3,
			"vol_window":   2,
			"vol_mult":     1.5,
		},
	})
	if err != nil {
		t.Fatalf("RunPipeline failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "B" {
		t.Fatalf("expected [B], got %+v", picks)
	}
	if !strings.Contains(picks[0].Reason, "; ") {
		t.Fatalf("expected merged reason with '; ', got %q", picks[0].Reason)
	}
	if _, ok := picks[0].Meta["turtle_trade"]; !ok {
		t.Fatalf("expected namespaced turtle_trade meta: %+v", picks[0].Meta)
	}
	if _, ok := picks[0].Meta["ma_volume"]; !ok {
		t.Fatalf("expected namespaced ma_volume meta: %+v", picks[0].Meta)
	}

	// Nested per-screener Params isolate shared parameter names between stages.
	nested, err := RunPipeline([]string{"turtle_trade", "ma_volume"}, ctx, []string{"A", "B", "C"}, Options{
		Params: map[string]any{
			"turtle_trade": map[string]any{"window": 3, "min_turnover": 8e8},
			"ma_volume":    map[string]any{"ma_window": 3, "vol_window": 2, "vol_mult": 2.5},
		},
	})
	if err != nil {
		t.Fatalf("RunPipeline nested params failed: %v", err)
	}
	if len(nested) != 1 || nested[0].Code != "B" {
		t.Fatalf("expected only [B] with nested params, got %+v", nested)
	}
}

type badScoreScreener struct{}

func (badScoreScreener) Name() string        { return "test_bad_score" }
func (badScoreScreener) Description() string { return "emits NaN/Inf scores" }
func (badScoreScreener) Screen(BarContext, []string, Options) ([]Pick, error) {
	return []Pick{
		{Code: "NAN", Score: math.NaN()},
		{Code: "INF", Score: math.Inf(1)},
		{Code: "OK", Score: 1.5},
	}, nil
}

func TestRunFiltersNonFiniteScores(t *testing.T) {
	MustRegister(badScoreScreener{})
	picks, err := Run("test_bad_score", &wtdtservo.StaticContext{}, nil, Options{})
	if err != nil {
		t.Fatalf("Run failed: %v", err)
	}
	if len(picks) != 1 || picks[0].Code != "OK" {
		t.Fatalf("expected only OK pick, got %+v", picks)
	}
}
