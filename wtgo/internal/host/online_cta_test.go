package host

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

type extAPIStrategy struct {
	ticksSeen int
	condSeen  int
	fund      float64
}

func (s *extAPIStrategy) Name() string { return "ext_api_test" }
func (s *extAPIStrategy) OnInit(ctx cta.Context) error {
	if err := ctx.SubTicks("SSE.ETF.510300"); err != nil {
		return err
	}
	ctx.RegisterIndex("test_idx", 1)
	ctx.RegisterIndexLine("test_idx", "line1", 0)
	ctx.SetChartKline("SSE.ETF.510300", "d1")
	return nil
}
func (s *extAPIStrategy) OnSessionBegin(ctx cta.Context, _ uint32) error { return nil }
func (s *extAPIStrategy) OnSessionEnd(ctx cta.Context, _ uint32) error   { return nil }
func (s *extAPIStrategy) OnBar(ctx cta.Context, _ cta.SeriesKey, _ cta.Bar) error {
	return nil
}
func (s *extAPIStrategy) OnTick(ctx cta.Context, _ string, _ cta.Tick) error {
	s.ticksSeen++
	return nil
}
func (s *extAPIStrategy) OnCondTriggered(ctx cta.Context, _ string, _, _ float64, _ string) error {
	s.condSeen++
	return nil
}
func (s *extAPIStrategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	s.fund = ctx.GetFundData(0)
	ctx.SetIndexValue("test_idx", "line1", 42.5)
	ctx.AddChartMark(4.0, "buy", "mark1")
	if err := ctx.EnterLong("SSE.ETF.510300", 100, "el", 0, 0); err != nil {
		return err
	}
	if err := ctx.ExitLong("SSE.ETF.510300", 100, "xl", 0, 0); err != nil {
		return err
	}
	return nil
}

type dummyLoader struct{}

func (dummyLoader) LoadFinalHisBars(string, string) ([]cta.Bar, bool)      { return nil, false }
func (dummyLoader) LoadRawHisBars(string, string) ([]cta.Bar, bool)        { return nil, false }
func (dummyLoader) LoadAdjFactors(string) ([]uint32, []float64, bool)      { return nil, nil, false }
func (dummyLoader) LoadRawTicks(string, uint32) ([]cta.Tick, bool)         { return nil, false }

func TestExtendedCTAAPIsAndExtLoader(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	fb := porter.NewFakeBackend()
	fb.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "tick", StdCode: "SSE.ETF.510300", Tick: cta.Tick{Price: 4.1}},
		{Kind: "cond", StdCode: "SSE.ETF.510300", Target: 100, Price: 4.1, UserTag: "c1"},
		{Kind: "calc", CurDate: 20240102, CurTime: 1500},
		{Kind: "session_end", TradingDate: 20240102},
	}

	s := &extAPIStrategy{}
	res, err := RunBacktest(fb, BacktestConfig{
		OutDir:          t.TempDir(),
		SkipManifestChk: true,
		ExtDataLoader:   dummyLoader{},
	}, s)
	if err != nil {
		t.Fatalf("RunBacktest failed: %v", err)
	}
	if !fb.ExtDataEnabled {
		t.Fatal("expected ExtDataLoader to be registered")
	}
	if s.ticksSeen != 1 || s.condSeen != 1 || res.Stats.TickEvents != 1 {
		t.Fatalf("unexpected callback counts: ticks=%d cond=%d stats=%+v", s.ticksSeen, s.condSeen, res.Stats)
	}
	if s.fund != 1000000.0 {
		t.Fatalf("expected fund 1000000, got %v", s.fund)
	}
	if len(fb.SetPosCalls) != 2 || fb.SetPosCalls[0].Op != "enter_long" || fb.SetPosCalls[1].Op != "exit_long" {
		t.Fatalf("unexpected writes: %+v", fb.SetPosCalls)
	}
	if fb.IndexValues["test_idx.line1"] != 42.5 || len(fb.ChartMarks) != 1 {
		t.Fatalf("chart/index hooks missing: idx=%+v marks=%+v", fb.IndexValues, fb.ChartMarks)
	}
}

func TestOnlineReadOnlyBlocksWritesAndWritesAudit(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	outDir := t.TempDir()
	stopFile := filepath.Join(outDir, "stop-request.json")
	fo := porter.NewFakeOnlineBackend()
	fo.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "calc", CurDate: 20240102, CurTime: 1500},
		{Kind: "session_end", TradingDate: 20240102},
	}

	// Pre-create stop file so RunOnlineCTA exits promptly after RunPorter returns.
	if err := os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644); err != nil {
		t.Fatal(err)
	}

	res, err := RunOnlineCTA(fo, OnlineCTAConfig{
		OutDir:          outDir,
		Mode:            "readonly",
		UseExtParser:    true,
		UseExtExecuter:  true,
		StopRequestFile: stopFile,
		MaxRunSeconds:   2,
		SkipManifestChk: true,
		ReplayTicks:     []cta.Tick{{Exchg: "SSE", Code: "510300", Price: 4.0}},
	}, &extAPIStrategy{})
	if err != nil {
		t.Fatalf("RunOnlineCTA readonly failed: %v", err)
	}
	if len(fo.SetPosCalls) != 0 {
		t.Fatalf("readonly mode must NOT forward native writes, got %+v", fo.SetPosCalls)
	}
	if res.Status.Stats.ReadOnlyBlockedWrites != 2 {
		t.Fatalf("expected 2 blocked writes, got %d", res.Status.Stats.ReadOnlyBlockedWrites)
	}
	if len(fo.ExtExecuters) != 0 {
		t.Fatalf("readonly mode must NOT create ExtExecuter, got %+v", fo.ExtExecuters)
	}
	raw, err := os.ReadFile(res.AuditLogPath)
	if err != nil || !strings.Contains(string(raw), `"blocked":true`) {
		t.Fatalf("expected audit_signals.jsonl with blocked:true, err=%v body=%q", err, string(raw))
	}
	if len(fo.PushedTicks) != 1 {
		t.Fatalf("expected 1 pushed tick via ExtParser, got %d", len(fo.PushedTicks))
	}
	if res.Status.State != "stopped" || !res.Status.StopRequested {
		t.Fatalf("expected stopped status, got %+v", res.Status)
	}
}

func TestOnlineRejectsLiveBrokerTraderModule(t *testing.T) {
	fo := porter.NewFakeOnlineBackend()
	for _, mod := range []string{"TraderQMT", "libTraderCTP.so", "xtp_trader"} {
		_, err := RunOnlineCTA(fo, OnlineCTAConfig{
			OutDir:          t.TempDir(),
			Mode:            "sim",
			RawTraderModule: mod,
			SkipManifestChk: true,
		}, &extAPIStrategy{})
		if err == nil {
			t.Fatalf("expected refusal for live broker module %q", mod)
		}
	}
	_ = time.Millisecond
}

func TestOnlineReadOnlyMixedFIFOAuditOrder(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	outDir := t.TempDir()
	stopFile := filepath.Join(outDir, "stop-request.json")
	_ = os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644)
	fo := porter.NewFakeOnlineBackend()
	fo.Events = []porter.FakeEvent{
		{Kind: "calc", CurDate: 20240102, CurTime: 1500},
	}
	stra := &testStrategy{
		name: "fifo_ro",
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			_ = ctx.EnterLong("SSE.ETF.510300", 100, "e1", 0, 0)
			_ = ctx.SetTargetPosition("SSE.ETF.510300", 200, "s1")
			return ctx.ExitLong("SSE.ETF.510300", 100, "x1", 0, 0)
		},
	}
	res, err := RunOnlineCTA(fo, OnlineCTAConfig{
		OutDir: outDir, Mode: "readonly", StopRequestFile: stopFile, MaxRunSeconds: 1, SkipManifestChk: true,
	}, stra)
	if err != nil {
		t.Fatalf("RunOnlineCTA readonly failed: %v", err)
	}
	if len(fo.SetPosCalls) != 0 || res.Status.Stats.ReadOnlyBlockedWrites != 3 {
		t.Fatalf("expected 0 writes and 3 blocked, got calls=%+v stats=%+v", fo.SetPosCalls, res.Status.Stats)
	}
	raw, err := os.ReadFile(res.AuditLogPath)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 3 {
		t.Fatalf("expected 3 audit lines, got %d: %q", len(lines), string(raw))
	}
	wantAudit := []struct {
		op  string
		tag string
		qty float64
	}{
		{"enter_long", "e1", 100},
		{"set_position", "s1", 200},
		{"exit_long", "x1", 100},
	}
	for i, w := range wantAudit {
		var rec struct {
			Op      string  `json:"op"`
			Tag     string  `json:"tag"`
			Qty     float64 `json:"qty"`
			Blocked bool    `json:"blocked"`
		}
		if err := json.Unmarshal([]byte(lines[i]), &rec); err != nil {
			t.Fatalf("audit[%d] invalid JSON %q: %v", i, lines[i], err)
		}
		if rec.Op != w.op || rec.Tag != w.tag || rec.Qty != w.qty || !rec.Blocked {
			t.Fatalf("audit[%d] mismatch: got %+v, want %+v (blocked=true)", i, rec, w)
		}
	}
}
