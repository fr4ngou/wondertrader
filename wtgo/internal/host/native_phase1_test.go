//go:build cgo && linux

package host

import (
	"context"
	"encoding/csv"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

type memExtLoader struct {
	bars  []cta.Bar
	calls int
}

func (m *memExtLoader) LoadFinalHisBars(stdCode, period string) ([]cta.Bar, bool) {
	m.calls++
	if period == "d1" && len(m.bars) > 0 {
		return m.bars, true
	}
	return nil, false
}
func (m *memExtLoader) LoadRawHisBars(stdCode, period string) ([]cta.Bar, bool) {
	m.calls++
	return nil, false
}
func (m *memExtLoader) LoadAdjFactors(stdCode string) ([]uint32, []float64, bool) {
	return nil, nil, false
}
func (m *memExtLoader) LoadRawTicks(stdCode string, uDate uint32) ([]cta.Tick, bool) {
	return nil, false
}

type chartAndOrderStrategy struct {
	code     string
	calcN    int
	lastFund float64
}

func (s *chartAndOrderStrategy) Name() string { return "phase1_native_ext" }
func (s *chartAndOrderStrategy) OnInit(ctx cta.Context) error {
	_, err := ctx.RegisterMainBars(s.code, "d1", 10)
	if err != nil {
		return err
	}
	ctx.SetChartKline(s.code, "d1")
	ctx.RegisterIndex("custom_ind", 1)
	ctx.RegisterIndexLine("custom_ind", "val", 0)
	ctx.AddIndexBaseline("custom_ind", "val", 0.0)
	return nil
}
func (s *chartAndOrderStrategy) OnSessionBegin(ctx cta.Context, _ uint32) error { return nil }
func (s *chartAndOrderStrategy) OnSessionEnd(ctx cta.Context, _ uint32) error   { return nil }
func (s *chartAndOrderStrategy) OnBar(ctx cta.Context, _ cta.SeriesKey, _ cta.Bar) error {
	return nil
}
func (s *chartAndOrderStrategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	s.calcN++
	s.lastFund = ctx.GetFundData(0)
	px := ctx.GetPrice(s.code)
	ctx.SetIndexValue("custom_ind", "val", px)
	if s.calcN == 2 {
		ctx.AddChartMark(px, "buy", "el_2")
		return ctx.EnterLong(s.code, 100, "el", 0, 0)
	}
	if s.calcN == 5 {
		ctx.AddChartMark(px, "sell", "xl_5")
		return ctx.ExitLong(s.code, 100, "xl", 0, 0)
	}
	return nil
}

func TestNativePhase1ExtAPIAndExtDataLoader(t *testing.T) {
	rtDir := os.Getenv("WT_NATIVE_RUNTIME")
	if rtDir == "" {
		t.Skip("set WT_NATIVE_RUNTIME to run native WtBtPorter Phase 1 test")
	}
	if os.Getenv("WT_NATIVE_PHASE1_SUBPROC") != "1" {
		// Honor WT's 1-run-per-process policy and isolate C++ static destructors from the main test process.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.v", "-test.run", "^TestNativePhase1ExtAPIAndExtDataLoader$")
		cmd.Env = append(os.Environ(), "WT_NATIVE_PHASE1_SUBPROC=1")
		out, err := cmd.CombinedOutput()
		t.Logf("%s", string(out))
		if err != nil {
			t.Fatalf("native Phase1 subprocess failed: %v", err)
		}
		return
	}
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	baseDir := t.TempDir()
	common := filepath.Join(baseDir, "common")
	storage := filepath.Join(baseDir, "storage")
	outDir := filepath.Join(baseDir, "out")
	_ = os.MkdirAll(common, 0o755)
	_ = os.MkdirAll(filepath.Join(storage, "his", "day"), 0o755)

	writeFile := func(name, content string) string {
		p := filepath.Join(common, name)
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	comm := writeFile("commodities.json", `{"SSE":{"ETF":{"name":"ETF","precision":3,"pricetick":0.001,"session":"SD0930","trademode":0,"volscale":1}}}`)
	cont := writeFile("contracts.json", `{"SSE":{"510300":{"area":"","code":"510300","exchg":"SSE","name":"510300","product":"ETF","rules":""}}}`)
	sess := writeFile("sessions.json", `{"SD0930":{"name":"A","auction":{"from":925,"to":930},"sections":[{"from":930,"to":1130},{"from":1300,"to":1500}]}}`)
	hol := writeFile("holidays.json", `{"CHINA":[]}`)
	fees := writeFile("fees.json", `{"SSE.ETF":{"open":0.0003,"close":0.0003,"closetoday":0.0003,"byvolume":false}}`)

	dates := []uint32{20240102, 20240103, 20240104, 20240105, 20240108, 20240109, 20240110, 20240111}
	bars := make([]cta.Bar, 0, len(dates))
	for i, d := range dates {
		p := 3.5 + float64(i)*0.05
		bars = append(bars, cta.Bar{
			Date:      d,
			CloseTime: uint64(d),
			Open:      p - 0.01,
			High:      p + 0.02,
			Low:       p - 0.02,
			Close:     p,
			Settle:    p,
			Volume:    100000,
			Money:     100000 * p,
		})
	}
	loader := &memExtLoader{bars: bars}
	backend, err := porter.NewNativeBackend()
	if err != nil {
		t.Fatal(err)
	}
	stra := &chartAndOrderStrategy{code: "SSE.ETF.510300"}
	res, err := RunBacktest(backend, BacktestConfig{
		LibraryPath:   filepath.Join(rtDir, "libWtBtPorter.so"),
		RuntimeDir:    rtDir,
		OutDir:        outDir,
		StorageDir:    storage,
		CommodityFile: comm,
		ContractFile:  cont,
		SessionFile:   sess,
		HolidayFile:   hol,
		FeesFile:      fees,
		StartTime:     202401020000,
		EndTime:       202401112359,
		PersistData:   true,
		ExtDataLoader: loader,
	}, stra)
	if err != nil {
		t.Fatalf("native ext backtest failed: %v", err)
	}
	if loader.calls == 0 {
		t.Fatal("expected ExtDataLoader to be invoked by WtBtPorter")
	}
	if res.Stats.CalcCalls == 0 || res.Stats.TargetSubmissions != 2 {
		t.Fatalf("unexpected stats: %+v", res.Stats)
	}
	// Verify chart/index outputs were generated.
	for _, fn := range []string{"trades.csv", "signals.csv"} {
		p := filepath.Join(res.StrategyOut, fn)
		raw, rerr := os.ReadFile(p)
		if rerr != nil || len(raw) == 0 {
			t.Fatalf("expected non-empty %s, err=%v len=%d", p, rerr, len(raw))
		}
	}
	t.Logf("PASS native Phase1 ext: ext_calls=%d calcs=%d targets=%d last_fund=%.2f out=%s",
		loader.calls, res.Stats.CalcCalls, res.Stats.TargetSubmissions, stra.lastFund, res.StrategyOut)
}

type nativeFIFOStrategy struct {
	code  string
	calcN int
}

func (s *nativeFIFOStrategy) Name() string { return "native_fifo_seq" }
func (s *nativeFIFOStrategy) OnInit(ctx cta.Context) error {
	_, err := ctx.RegisterMainBars(s.code, "d1", 10)
	return err
}
func (s *nativeFIFOStrategy) OnSessionBegin(cta.Context, uint32) error            { return nil }
func (s *nativeFIFOStrategy) OnSessionEnd(cta.Context, uint32) error              { return nil }
func (s *nativeFIFOStrategy) OnBar(cta.Context, cta.SeriesKey, cta.Bar) error     { return nil }
func (s *nativeFIFOStrategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	s.calcN++
	if s.calcN == 2 {
		// Mixed FIFO + consecutive same-symbol SetTargetPosition in a single WT callback.
		if err := ctx.EnterLong(s.code, 100, "e1", 0, 0); err != nil {
			return err
		}
		if err := ctx.SetTargetPosition(s.code, 200, "s1"); err != nil {
			return err
		}
		if err := ctx.ExitLong(s.code, 100, "x1", 0, 0); err != nil {
			return err
		}
		if err := ctx.SetTargetPosition(s.code, 300, "s2"); err != nil {
			return err
		}
		return ctx.SetTargetPosition(s.code, 0, "s3")
	}
	return nil
}

func TestNativeFIFOSignalSequence(t *testing.T) {
	rtDir := os.Getenv("WT_NATIVE_RUNTIME")
	if rtDir == "" {
		t.Skip("set WT_NATIVE_RUNTIME to run native WtBtPorter FIFO test")
	}
	if os.Getenv("WT_NATIVE_FIFO_SUBPROC") != "1" {
		// WonderTrader caches WtHelper::getOutputDir() in process-global state;
		// run this second native backtest in its own process to honor 1-run-per-process.
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		cmd := exec.CommandContext(ctx, os.Args[0], "-test.v", "-test.run", "^TestNativeFIFOSignalSequence$")
		cmd.Env = append(os.Environ(), "WT_NATIVE_FIFO_SUBPROC=1")
		out, err := cmd.CombinedOutput()
		t.Logf("%s", string(out))
		if err != nil {
			t.Fatalf("native FIFO subprocess failed: %v", err)
		}
		return
	}
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	baseDir := t.TempDir()
	common := filepath.Join(baseDir, "common")
	storage := filepath.Join(baseDir, "storage")
	outDir := filepath.Join(baseDir, "out")
	_ = os.MkdirAll(common, 0o755)
	_ = os.MkdirAll(filepath.Join(storage, "his", "day"), 0o755)

	writeFile := func(name, content string) string {
		p := filepath.Join(common, name)
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}
	comm := writeFile("commodities.json", `{"SSE":{"ETF":{"name":"ETF","precision":3,"pricetick":0.001,"session":"SD0930","trademode":0,"volscale":1}}}`)
	cont := writeFile("contracts.json", `{"SSE":{"510300":{"area":"","code":"510300","exchg":"SSE","name":"510300","product":"ETF","rules":""}}}`)
	sess := writeFile("sessions.json", `{"SD0930":{"name":"A","auction":{"from":925,"to":930},"sections":[{"from":930,"to":1130},{"from":1300,"to":1500}]}}`)
	hol := writeFile("holidays.json", `{"CHINA":[]}`)
	fees := writeFile("fees.json", `{"SSE.ETF":{"open":0.0003,"close":0.0003,"closetoday":0.0003,"byvolume":false}}`)

	dates := []uint32{20240102, 20240103, 20240104, 20240105, 20240108}
	bars := make([]cta.Bar, 0, len(dates))
	for i, d := range dates {
		p := 3.5 + float64(i)*0.05
		bars = append(bars, cta.Bar{
			Date: d, CloseTime: uint64(d), Open: p - 0.01, High: p + 0.02, Low: p - 0.02,
			Close: p, Settle: p, Volume: 100000, Money: 100000 * p,
		})
	}
	loader := &memExtLoader{bars: bars}
	backend, err := porter.NewNativeBackend()
	if err != nil {
		t.Fatal(err)
	}
	res, err := RunBacktest(backend, BacktestConfig{
		LibraryPath:   filepath.Join(rtDir, "libWtBtPorter.so"),
		RuntimeDir:    rtDir,
		OutDir:        outDir,
		StorageDir:    storage,
		CommodityFile: comm,
		ContractFile:  cont,
		SessionFile:   sess,
		HolidayFile:   hol,
		FeesFile:      fees,
		StartTime:     202401020000,
		EndTime:       202401082359,
		PersistData:   true,
		ExtDataLoader: loader,
	}, &nativeFIFOStrategy{code: "SSE.ETF.510300"})
	if err != nil {
		t.Fatalf("native FIFO backtest failed: %v", err)
	}
	if res.Stats.TargetSubmissions != 5 {
		t.Fatalf("expected 5 queued writes submitted in FIFO, got %+v", res.Stats)
	}
	raw, err := os.ReadFile(filepath.Join(res.StrategyOut, "signals.csv"))
	if err != nil {
		t.Fatalf("read signals.csv: %v", err)
	}
	t.Logf("PASS native FIFO: targets=%d signals.csv:\n%s", res.Stats.TargetSubmissions, string(raw))
	sigStr := string(raw)
	if len(sigStr) == 0 {
		t.Fatal("expected non-empty signals.csv")
	}
	// Verify all 5 requests arrived at native WT in exact FIFO order without merging.
	rows, err := csv.NewReader(strings.NewReader(sigStr)).ReadAll()
	if err != nil {
		t.Fatalf("parse signals.csv: %v", err)
	}
	if len(rows) != 6 {
		t.Fatalf("expected header + 5 FIFO signal rows, got %d:\n%s", len(rows), sigStr)
	}
	want := []struct {
		target string
		tag    string
	}{
		{"100", "e1"},
		{"200", "s1"},
		{"100", "x1"},
		{"300", "s2"},
		{"0", "s3"},
	}
	for i, w := range want {
		cols := rows[i+1]
		if len(cols) < 5 || cols[1] != w.target || cols[4] != w.tag {
			t.Fatalf("FIFO row %d mismatch: want target=%s tag=%s, got %v", i, w.target, w.tag, cols)
		}
	}
}
