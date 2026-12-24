package host

import (
	"encoding/json"
	"errors"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/sel"
)

func TestBarDeduplicatorConcurrentRace(t *testing.T) {
	d := NewBarDeduplicator()
	key := cta.SeriesKey{Symbol: "SSE.ETF.510300", Period: "m1", Adjustment: cta.AdjNone}
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for i := 1; i <= 200; i++ {
				ts := uint64(202401020930 + i)
				if id%3 == 0 {
					d.Seed(key, ts)
				} else if id%3 == 1 {
					_, _ = d.LastClosed(key)
				} else {
					_ = d.CheckAndAdvance(key, ts)
				}
			}
		}(g)
	}
	wg.Wait()
	last, ok := d.LastClosed(key)
	if !ok || last != 202401021130 {
		t.Fatalf("unexpected final LastClosed: ok=%v last=%d", ok, last)
	}
}

type asyncOnlineBackend struct {
	*porter.FakeOnlineBackend
	cb          porter.Callbacks
	mode        string // "cta", "hft", "sel"
	failOn      string
	inFlight    atomic.Int32
	raceOnRel   atomic.Bool
	relCalled   atomic.Bool
	closeCalled atomic.Bool
	stopEmit    chan struct{}
	emitWG      sync.WaitGroup
}

func newAsyncOnlineBackend(mode string) *asyncOnlineBackend {
	return &asyncOnlineBackend{
		FakeOnlineBackend: porter.NewFakeOnlineBackend(),
		mode:              mode,
		stopEmit:          make(chan struct{}),
	}
}

func (a *asyncOnlineBackend) RegisterCTACallbacks(cb porter.Callbacks) error {
	a.cb = cb
	return a.FakeOnlineBackend.RegisterCTACallbacks(cb)
}
func (a *asyncOnlineBackend) RegisterHFTCallbacks(cb porter.Callbacks) error {
	a.cb = cb
	return a.FakeOnlineBackend.RegisterHFTCallbacks(cb)
}
func (a *asyncOnlineBackend) RegisterSELCallbacks(cb porter.Callbacks) error {
	a.cb = cb
	return a.FakeOnlineBackend.RegisterSELCallbacks(cb)
}
func (a *asyncOnlineBackend) ConfigPorter(cfgFile string, isFile bool) error {
	if a.failOn == "config" {
		return errors.New("injected config error")
	}
	return a.FakeOnlineBackend.ConfigPorter(cfgFile, isFile)
}
func (a *asyncOnlineBackend) RunPorter(async bool) error {
	if a.failOn == "run" {
		return errors.New("injected run error")
	}
	a.emitWG.Add(1)
	go func() {
		defer a.emitWG.Done()
		if a.cb.OnInit != nil {
			a.cb.OnInit(1)
		}
		for i := 0; i < 40; i++ {
			select {
			case <-a.stopEmit:
				return
			default:
			}
			switch a.mode {
			case "cta":
				if a.cb.OnBar != nil {
					a.cb.OnBar(1, "SSE.ETF.510300", "d1", makeDayBar(uint32(20240102+i), 3.5+float64(i)*0.01))
				}
				if a.cb.OnCalculate != nil {
					a.cb.OnCalculate(1, uint32(20240102+i), 1500)
				}
			case "hft":
				if a.cb.OnHftChannel != nil {
					a.cb.OnHftChannel(1, "sim_mocker", porter.ChnlEventReady)
				}
				if a.cb.OnTick != nil {
					a.cb.OnTick(1, "CFFEX.IF.HOT", cta.Tick{Price: 4000 + float64(i)})
				}
			case "sel":
				if a.cb.OnEvent != nil {
					a.cb.OnEvent(porter.EventEngineInit, 0, 0)
				}
				if a.cb.OnCalculate != nil {
					a.cb.OnCalculate(1, uint32(20240102+i), 1500)
				}
			}
			time.Sleep(5 * time.Millisecond)
		}
	}()
	return nil
}
func (a *asyncOnlineBackend) ReleasePorter() error {
	if a.inFlight.Load() > 0 {
		a.raceOnRel.Store(true)
	}
	a.relCalled.Store(true)
	close(a.stopEmit)
	a.emitWG.Wait()
	return a.FakeOnlineBackend.ReleasePorter()
}
func (a *asyncOnlineBackend) Close() error {
	a.closeCalled.Store(true)
	return a.FakeOnlineBackend.Close()
}

func TestAsyncOnlineHostsRaceAndDrain(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	// 1. Async Online CTA
	t.Run("CTA", func(t *testing.T) {
		ab := newAsyncOnlineBackend("cta")
		outDir := t.TempDir()
		stopFile := filepath.Join(outDir, "stop-request.json")
		go func() {
			time.Sleep(150 * time.Millisecond)
			_ = os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644)
		}()
		stra := &testStrategy{
			name: "async_cta",
			onCalc: func(ctx cta.Context, d, tm uint32) error {
				ab.inFlight.Add(1)
				defer ab.inFlight.Add(-1)
				time.Sleep(10 * time.Millisecond)
				return ctx.SetTargetPosition("SSE.ETF.510300", 100, "tag")
			},
		}
		res, err := RunOnlineCTA(ab, OnlineCTAConfig{
			OutDir: outDir, Mode: "readonly", StopRequestFile: stopFile, MaxRunSeconds: 2, SkipManifestChk: true,
		}, stra)
		if err != nil {
			t.Fatalf("RunOnlineCTA failed: %v", err)
		}
		if ab.raceOnRel.Load() {
			t.Fatal("ReleasePorter called while CTA callback was still in-flight")
		}
		if !ab.relCalled.Load() || !ab.closeCalled.Load() || res.Status.State != "stopped" {
			t.Fatalf("expected clean release/close, got rel=%v close=%v status=%+v", ab.relCalled.Load(), ab.closeCalled.Load(), res.Status)
		}
	})

	// 2. Async Online HFT
	t.Run("HFT", func(t *testing.T) {
		ab := newAsyncOnlineBackend("hft")
		outDir := t.TempDir()
		stopFile := filepath.Join(outDir, "stop-request.json")
		go func() {
			time.Sleep(150 * time.Millisecond)
			_ = os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644)
		}()
		stra := &slowHFTStra{inFlight: &ab.inFlight}
		st, err := RunOnlineHFT(ab, HFTOnlineConfig{
			OutDir: outDir, Mode: "readonly", StopRequestFile: stopFile, MaxRunSeconds: 2, SkipManifestChk: true,
		}, stra)
		if err != nil {
			t.Fatalf("RunOnlineHFT failed: %v", err)
		}
		if ab.raceOnRel.Load() {
			t.Fatal("ReleasePorter called while HFT callback was still in-flight")
		}
		if !ab.relCalled.Load() || !ab.closeCalled.Load() || st.State != "stopped" {
			t.Fatalf("expected clean release/close, got rel=%v close=%v st=%+v", ab.relCalled.Load(), ab.closeCalled.Load(), st)
		}
	})

	// 3. Async Online SEL
	t.Run("SEL", func(t *testing.T) {
		ab := newAsyncOnlineBackend("sel")
		outDir := t.TempDir()
		stopFile := filepath.Join(outDir, "stop-request.json")
		go func() {
			time.Sleep(150 * time.Millisecond)
			_ = os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644)
		}()
		stra := &slowSELStra{inFlight: &ab.inFlight}
		st, err := RunOnlineSEL(ab, SELOnlineConfig{
			OutDir: outDir, Mode: "readonly", StopRequestFile: stopFile, MaxRunSeconds: 2, SkipManifestChk: true,
		}, stra)
		if err != nil {
			t.Fatalf("RunOnlineSEL failed: %v", err)
		}
		if ab.raceOnRel.Load() {
			t.Fatal("ReleasePorter called while SEL callback was still in-flight")
		}
		if !ab.relCalled.Load() || !ab.closeCalled.Load() || st.State != "stopped" {
			t.Fatalf("expected clean release/close, got rel=%v close=%v st=%+v", ab.relCalled.Load(), ab.closeCalled.Load(), st)
		}
	})

	// 4. Init/Config error cleanup
	t.Run("InitErrorCleanup", func(t *testing.T) {
		ab := newAsyncOnlineBackend("cta")
		ab.failOn = "config"
		_, err := RunOnlineCTA(ab, OnlineCTAConfig{
			OutDir: t.TempDir(), Mode: "readonly", SkipManifestChk: true,
		}, &testStrategy{name: "init_fail"})
		if err == nil {
			t.Fatal("expected config error")
		}
		if !ab.relCalled.Load() || !ab.closeCalled.Load() {
			t.Fatalf("expected ReleasePorter and Close on config error, got rel=%v close=%v", ab.relCalled.Load(), ab.closeCalled.Load())
		}
	})
}

type slowHFTStra struct {
	dummyHFTStra
	inFlight *atomic.Int32
}

func (s *slowHFTStra) OnTick(ctx hft.Context, code string, _ cta.Tick) error {
	s.inFlight.Add(1)
	defer s.inFlight.Add(-1)
	time.Sleep(10 * time.Millisecond)
	_, err := ctx.Buy(code, 4000, 1, "b", 0)
	return err
}

type slowSELStra struct {
	dummySELStra
	inFlight *atomic.Int32
}

func (s *slowSELStra) OnCalculate(ctx sel.Context, _, _ uint32) error {
	s.inFlight.Add(1)
	defer s.inFlight.Add(-1)
	time.Sleep(10 * time.Millisecond)
	return ctx.SetPosition("SSE.ETF.510300", 100, "sel")
}

func TestValidateTraderConfigRecursiveAndWhitelist(t *testing.T) {
	dir := t.TempDir()
	write := func(rel, body string) string {
		p := filepath.Join(dir, rel)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}

	// Allowed: external traders.json with TraderMocker
	write("sub/traders_ok.json", `{"traders":[{"active":true,"id":"sim","module":"TraderMocker"}]}`)
	okCfg := write("cfg_ok.json", `{"traders":"sub/traders_ok.json"}`)
	if err := ValidateTraderConfigFile(okCfg); err != nil {
		t.Fatalf("expected TraderMocker to be allowed, got: %v", err)
	}

	// Allowed: YAML config with TraderMocker
	write("sub/traders_ok.yaml", "traders:\n  - active: true\n    id: sim\n    module: TraderMocker\n")
	okYaml := write("cfg_ok.yaml", "traders: sub/traders_ok.yaml\n")
	if err := ValidateTraderConfigFile(okYaml); err != nil {
		t.Fatalf("expected YAML TraderMocker to be allowed, got: %v", err)
	}

	// Rejected: all non-TraderMocker modules via external file
	for _, mod := range []string{"TraderOES", "TraderATP", "TraderYD", "TraderFEMAS", "TraderHTS", "TraderQMT", "TraderCTP", "TraderXTP"} {
		tf := write("bad_"+mod+".json", `{"traders":[{"active":true,"id":"live","module":"`+mod+`"}]}`)
		root := write("root_"+mod+".json", `{"traders":"`+filepath.Base(tf)+`"}`)
		if err := ValidateTraderConfigFile(root); err == nil {
			t.Fatalf("expected module %q in external traders file to be rejected", mod)
		}
		if err := ValidateTraderModule(mod); err == nil {
			t.Fatalf("expected ValidateTraderModule(%q) to reject", mod)
		}
	}

	// Rejected: missing external traders file
	missingCfg := write("missing.json", `{"traders":"does_not_exist.json"}`)
	if err := ValidateTraderConfigFile(missingCfg); err == nil {
		t.Fatal("expected missing external traders file to be rejected")
	}

	// Rejected: unparseable external traders file
	write("corrupt.json", `{not valid json or yaml: [`)
	corruptCfg := write("corrupt_root.json", `{"traders":"corrupt.json"}`)
	if err := ValidateTraderConfigFile(corruptCfg); err == nil {
		t.Fatal("expected unparseable external traders file to be rejected")
	}
}

func TestCommodityRulesAndOrderSafetyValidation(t *testing.T) {
	dir := t.TempDir()
	commPath := filepath.Join(dir, "commodities.json")
	if err := os.WriteFile(commPath, []byte(`{
		"SSE": {"ETF": {"trademode": 2, "minlots": 100}},
		"CFFEX": {"IF": {"trademode": 0, "minlots": 1}}
	}`), 0o644); err != nil {
		t.Fatal(err)
	}
	rules, err := LoadCommodityRules(commPath)
	if err != nil {
		t.Fatalf("LoadCommodityRules failed: %v", err)
	}
	if !rules["SSE.ETF"].LongOnly || rules["SSE.ETF"].MinLots != 100 {
		t.Fatalf("unexpected SSE.ETF rule: %+v", rules["SSE.ETF"])
	}
	if rules["CFFEX.IF"].LongOnly || rules["CFFEX.IF"].MinLots != 1 {
		t.Fatalf("unexpected CFFEX.IF rule: %+v", rules["CFFEX.IF"])
	}

	// CTA validation: reject NaN/Inf, qty<=0, short on LongOnly, partial odd-lot target 150, allow full close 0.
	fb := porter.NewFakeBackend()
	var mu sync.Mutex
	var stats cta.HostStats
	ctx := newContextImpl(1, cta.ModeBacktest, fb, &mu, &stats, rules, nil, nil)
	ctx.inCalculate = true

	if err := ctx.SetTargetPosition("SSE.ETF.510300", math.NaN(), "t"); err == nil {
		t.Fatal("expected NaN targetQty rejected")
	}
	if err := ctx.SetTargetPosition("SSE.ETF.510300", -100, "t"); err == nil {
		t.Fatal("expected negative targetQty on LongOnly rejected")
	}
	if err := ctx.SetTargetPosition("SSE.ETF.510300", 150, "t"); err == nil {
		t.Fatal("expected partial non-multiple targetQty=150 rejected when MinLots=100")
	}
	if err := ctx.SetTargetPosition("SSE.ETF.510300", 0, "t"); err != nil {
		t.Fatalf("expected full close to 0 allowed, got: %v", err)
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 0, "t", 0, 0); err == nil {
		t.Fatal("expected qty=0 rejected in EnterLong")
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 100, "t", math.NaN(), 0); err == nil {
		t.Fatal("expected NaN limitPrice rejected in EnterLong")
	}
	if err := ctx.EnterShort("SSE.ETF.510300", 100, "t", 0, 0); err == nil {
		t.Fatal("expected EnterShort on LongOnly rejected")
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 50, "t", 0, 0); err == nil {
		t.Fatal("expected EnterLong qty=50 rejected when MinLots=100")
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 200, "t", 3.5, 0); err != nil {
		t.Fatalf("expected valid EnterLong qty=200 allowed, got: %v", err)
	}

	// HFT validation
	var hStats hft.Stats
	curPos := 0.0
	hctx := &hftCtxImpl{
		handle: 1, mode: cta.ModeBacktest, statsMu: &mu, stats: &hStats, rules: rules,
		getPos: func(string, bool) float64 { return curPos },
		buy:    func(string, float64, float64, string, int) ([]uint32, error) { return []uint32{1}, nil },
		sell:   func(string, float64, float64, string, int) ([]uint32, error) { return []uint32{2}, nil },
	}
	if _, err := hctx.Buy("SSE.ETF.510300", math.Inf(1), 100, "b", 0); err == nil {
		t.Fatal("expected Inf price rejected in HFT Buy")
	}
	if _, err := hctx.Buy("SSE.ETF.510300", 3.5, 50, "b", 0); err == nil {
		t.Fatal("expected qty=50 rejected in HFT Buy when MinLots=100")
	}
	if _, err := hctx.Sell("SSE.ETF.510300", 3.5, 100, "s", 0); err == nil {
		t.Fatal("expected HFT Sell when flat on LongOnly rejected")
	}
	curPos = 100
	if _, err := hctx.Sell("SSE.ETF.510300", 3.5, 100, "s", 0); err != nil {
		t.Fatalf("expected HFT Sell closing long position allowed, got: %v", err)
	}

	// SEL validation
	var sStats sel.Stats
	sctx := &selCtxImpl{
		handle: 1, mode: cta.ModeBacktest, statsMu: &mu, stats: &sStats, rules: rules,
		inCalculate: true,
		setPos:      func(string, float64, string) error { return nil },
	}
	if err := sctx.SetPosition("SSE.ETF.510300", -100, "s"); err == nil {
		t.Fatal("expected negative SEL SetPosition on LongOnly rejected")
	}
	if err := sctx.SetPosition("SSE.ETF.510300", 150, "s"); err == nil {
		t.Fatal("expected odd-lot SEL SetPosition rejected")
	}
	if err := sctx.SetPosition("SSE.ETF.510300", 0, "s"); err != nil {
		t.Fatalf("expected SEL SetPosition to 0 allowed, got: %v", err)
	}
}

func TestTraderGuardPathTraversalAndCaseInsensitiveModule(t *testing.T) {
	for _, bad := range []string{
		"../TraderMocker",
		"/tmp/libTraderMocker.so",
		`C:\evil\TraderMocker.dll`,
		`sub\TraderMocker`,
		"a/b/TraderMocker",
	} {
		if err := ValidateTraderModule(bad); err == nil {
			t.Fatalf("expected path-like trader module %q to be rejected", bad)
		}
	}
	for _, ok := range []string{"TraderMocker", "libTraderMocker.so", "TraderMocker.dll"} {
		if err := ValidateTraderModule(ok); err != nil {
			t.Fatalf("expected bare TraderMocker module %q to be allowed, got %v", ok, err)
		}
	}

	dir := t.TempDir()
	for _, key := range []string{"Module", "MODULE", "MoDuLe"} {
		p := filepath.Join(dir, "cfg_"+key+".json")
		body := `{"traders":[{"active":true,"id":"live","` + key + `":"TraderQMT"}]}`
		if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
		if err := ValidateTraderConfigFile(p); err == nil {
			t.Fatalf("expected case-insensitive %q key with TraderQMT to be rejected", key)
		}
	}
}

type funcSELStra struct {
	onCalc func(ctx sel.Context, d, tm uint32) error
}

func (f funcSELStra) Name() string                                        { return "sel_fn" }
func (f funcSELStra) OnInit(sel.Context) error                            { return nil }
func (f funcSELStra) OnSessionBegin(sel.Context, uint32) error            { return nil }
func (f funcSELStra) OnSessionEnd(sel.Context, uint32) error              { return nil }
func (f funcSELStra) OnBar(sel.Context, string, string, cta.Bar) error    { return nil }
func (f funcSELStra) OnTick(sel.Context, string, cta.Tick) error          { return nil }
func (f funcSELStra) OnCalculate(ctx sel.Context, d, tm uint32) error     { return f.onCalc(ctx, d, tm) }

func TestSELInCalculateGateQueueAndRollback(t *testing.T) {
	var mu sync.Mutex
	var stats sel.Stats
	var flushed []string
	var audited []string
	var failSetPos bool

	sctx := &selCtxImpl{
		handle: 1, mode: cta.ModeOnlineSim, statsMu: &mu, stats: &stats,
		setPos: func(code string, qty float64, tag string) error {
			if failSetPos {
				return errors.New("backend setPos failed")
			}
			flushed = append(flushed, code+":"+tag)
			return nil
		},
		onAudit: func(m cta.RunMode, d, tm uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
			audited = append(audited, m.String()+":"+op+":"+code+":"+tag)
		},
	}

	// Outside OnCalculate must fail.
	if err := sctx.SetPosition("SSE.ETF.510300", 100, "out"); !errors.Is(err, ErrWriteOutsideCalculate) {
		t.Fatalf("expected ErrWriteOutsideCalculate, got %v", err)
	}

	// Error in OnCalculate must discard queued writes.
	err := sctx.handleCalculate(funcSELStra{onCalc: func(ctx sel.Context, d, tm uint32) error {
		if e := ctx.SetPosition("SSE.ETF.510300", 100, "first"); e != nil {
			return e
		}
		return errors.New("abort calc")
	}}, 20240102, 1500)
	if err == nil || len(flushed) != 0 || stats.TargetSubmissions != 0 {
		t.Fatalf("expected rollback on error: err=%v flushed=%v stats=%+v", err, flushed, stats)
	}

	// Panic in OnCalculate must discard queued writes and clear inCalculate.
	func() {
		defer func() { _ = recover() }()
		_ = sctx.handleCalculate(funcSELStra{onCalc: func(ctx sel.Context, d, tm uint32) error {
			_ = ctx.SetPosition("SSE.ETF.510300", 200, "panic_write")
			panic("boom")
		}}, 20240102, 1500)
	}()
	if len(flushed) != 0 || sctx.inCalculate || len(sctx.pendingWrites) != 0 {
		t.Fatalf("expected rollback on panic: flushed=%v inCalc=%v pending=%d", flushed, sctx.inCalculate, len(sctx.pendingWrites))
	}

	// Backend failure must NOT increment TargetSubmissions or emit audit.
	failSetPos = true
	err = sctx.handleCalculate(funcSELStra{onCalc: func(ctx sel.Context, d, tm uint32) error {
		return ctx.SetPosition("SSE.ETF.510300", 100, "fail_be")
	}}, 20240102, 1500)
	if err == nil || stats.TargetSubmissions != 0 || len(audited) != 0 {
		t.Fatalf("expected no stats/audit on backend failure: err=%v stats=%+v audited=%v", err, stats, audited)
	}

	// Success flushes FIFO and emits ModeOnlineSim audit.
	failSetPos = false
	err = sctx.handleCalculate(funcSELStra{onCalc: func(ctx sel.Context, d, tm uint32) error {
		if e := ctx.SetPosition("SSE.ETF.510300", 100, "a"); e != nil {
			return e
		}
		return ctx.SetPosition("SSE.ETF.510500", 200, "b")
	}}, 20240102, 1500)
	if err != nil || len(flushed) != 2 || flushed[0] != "SSE.ETF.510300:a" || flushed[1] != "SSE.ETF.510500:b" {
		t.Fatalf("unexpected FIFO flush: err=%v flushed=%v", err, flushed)
	}
	if stats.TargetSubmissions != 2 || len(audited) != 2 {
		t.Fatalf("expected 2 submissions and 2 sim audits, got stats=%+v audited=%v", stats, audited)
	}
}

func TestHFTSimAuditPostSuccessStatsAndEmptyOutDir(t *testing.T) {
	// Empty OutDir rejected in all 4 HFT/SEL runners.
	if _, err := RunHFTBacktest(&fakeHFTBt{}, HFTBacktestConfig{OutDir: "   ", SkipManifestChk: true}, dummyHFTStra{}); err == nil {
		t.Fatal("expected RunHFTBacktest empty OutDir rejected")
	}
	if _, err := RunOnlineHFT(porter.NewFakeOnlineBackend(), HFTOnlineConfig{OutDir: "", Mode: "readonly", SkipManifestChk: true}, dummyHFTStra{}); err == nil {
		t.Fatal("expected RunOnlineHFT empty OutDir rejected")
	}
	if _, err := RunSELBacktest(&fakeSELBt{}, SELBacktestConfig{OutDir: "\t", SkipManifestChk: true}, dummySELStra{}); err == nil {
		t.Fatal("expected RunSELBacktest empty OutDir rejected")
	}
	if _, err := RunOnlineSEL(porter.NewFakeOnlineBackend(), SELOnlineConfig{OutDir: "", Mode: "readonly", SkipManifestChk: true}, dummySELStra{}); err == nil {
		t.Fatal("expected RunOnlineSEL empty OutDir rejected")
	}

	// HFT post-success stats & ModeOnlineSim audit for Buy/Sell/Cancel/CancelAll.
	var mu sync.Mutex
	var stats hft.Stats
	var audited []string
	failAll := true
	hctx := &hftCtxImpl{
		handle: 1, mode: cta.ModeOnlineSim, statsMu: &mu, stats: &stats,
		getDate: func() uint32 { return 20240102 },
		getTime: func() uint32 { return 935 },
		getPos:  func(string, bool) float64 { return 100 },
		buy: func(string, float64, float64, string, int) ([]uint32, error) {
			if failAll {
				return nil, errors.New("buy fail")
			}
			return []uint32{1}, nil
		},
		sell: func(string, float64, float64, string, int) ([]uint32, error) {
			if failAll {
				return nil, errors.New("sell fail")
			}
			return []uint32{2}, nil
		},
		cancel: func(uint32) bool { return !failAll },
		cancelAll: func(string, bool) ([]uint32, error) {
			if failAll {
				return nil, errors.New("cancelAll fail")
			}
			return []uint32{1}, nil
		},
		onAudit: func(m cta.RunMode, d, tm uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
			audited = append(audited, op)
		},
	}

	_, _ = hctx.Buy("CFFEX.IF.HOT", 4000, 1, "b", 0)
	_, _ = hctx.Sell("CFFEX.IF.HOT", 4000, 1, "s", 0)
	_ = hctx.Cancel(1)
	_, _ = hctx.CancelAll("CFFEX.IF.HOT", true)
	if stats.BuyCalls != 0 || stats.SellCalls != 0 || stats.CancelCalls != 0 || len(audited) != 0 {
		t.Fatalf("expected 0 stats and 0 audits on backend failures, got stats=%+v audited=%v", stats, audited)
	}

	failAll = false
	if _, err := hctx.Buy("CFFEX.IF.HOT", 4000, 1, "b", 0); err != nil {
		t.Fatal(err)
	}
	if _, err := hctx.Sell("CFFEX.IF.HOT", 4000, 1, "s", 0); err != nil {
		t.Fatal(err)
	}
	if !hctx.Cancel(1) {
		t.Fatal("expected cancel true")
	}
	if _, err := hctx.CancelAll("CFFEX.IF.HOT", true); err != nil {
		t.Fatal(err)
	}
	if stats.BuyCalls != 1 || stats.SellCalls != 1 || stats.CancelCalls != 2 || len(audited) != 4 {
		t.Fatalf("expected post-success stats & 4 sim audits, got stats=%+v audited=%v", stats, audited)
	}
}

func TestCTAOddLotSellAndExitLongBoundary(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Positions["SSE.ETF.510300"] = 150
	rules := map[string]cta.CommodityRule{
		"SSE.ETF": {LongOnly: true, MinLots: 100},
	}
	var mu sync.Mutex
	var stats cta.HostStats
	ctx := newContextImpl(1, cta.ModeBacktest, fb, &mu, &stats, rules, nil, nil)
	ctx.inCalculate = true

	// 150 -> 100 sells delta 50 (odd-lot partial sell) -> must be rejected.
	if err := ctx.SetTargetPosition("SSE.ETF.510300", 100, "partial_odd"); err == nil {
		t.Fatal("expected partial odd-lot sell 150->100 to be rejected")
	}
	// 150 -> 0 full close -> must be allowed.
	if err := ctx.SetTargetPosition("SSE.ETF.510300", 0, "full_close"); err != nil {
		t.Fatalf("expected full close 150->0 to be allowed, got: %v", err)
	}

	// Negative lp/sp must be rejected.
	if err := ctx.EnterLong("SSE.ETF.510300", 100, "neg_lp", -1.0, 0); err == nil {
		t.Fatal("expected negative limitPrice rejected")
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 100, "neg_sp", 0, -0.5); err == nil {
		t.Fatal("expected negative stopPrice rejected")
	}

	// ExitLong odd-lot full close (150 == curPos) allowed, partial odd-lot (50) rejected.
	if err := ctx.ExitLong("SSE.ETF.510300", 50, "odd_partial", 0, 0); err == nil {
		t.Fatal("expected partial odd-lot ExitLong(50) rejected")
	}
	if err := ctx.ExitLong("SSE.ETF.510300", 150, "odd_full", 0, 0); err != nil {
		t.Fatalf("expected full-close ExitLong(150) allowed, got: %v", err)
	}
}

type failingConfigBT struct {
	*porter.FakeBackend
	released bool
}

func (f *failingConfigBT) ConfigBacktest(string, bool) error {
	return errors.New("config failed")
}
func (f *failingConfigBT) ReleaseBacktest() error {
	f.released = true
	return f.FakeBackend.ReleaseBacktest()
}

func TestRelativePathsAbsolutizedAndReleaseOnInitFailure(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	work := t.TempDir()
	if err := os.Chdir(work); err != nil {
		t.Fatal(err)
	}
	outDir := filepath.Join(work, "out")
	fb := &failingConfigBT{FakeBackend: porter.NewFakeBackend()}
	_, err := RunBacktest(fb, BacktestConfig{
		OutDir:          outDir,
		StorageDir:      "rel_storage",
		CommodityFile:   "rel_common/commodities.json",
		SkipManifestChk: true,
	}, &testStrategy{name: "rel_test"})
	if err == nil {
		t.Fatal("expected ConfigBacktest error")
	}
	if !fb.released {
		t.Fatal("expected ReleaseBacktest() called on ConfigBacktest failure")
	}

	raw, rerr := os.ReadFile(filepath.Join(outDir, "configbt.json"))
	if rerr != nil {
		t.Fatalf("read configbt.json: %v", rerr)
	}
	var doc map[string]interface{}
	if jerr := json.Unmarshal(raw, &doc); jerr != nil {
		t.Fatal(jerr)
	}
	replayer := doc["replayer"].(map[string]interface{})
	basefiles := replayer["basefiles"].(map[string]interface{})
	comm := basefiles["commodity"].(string)
	storePath := replayer["path"].(string)
	if !filepath.IsAbs(comm) || !strings.HasSuffix(comm, filepath.Join("rel_common", "commodities.json")) {
		t.Fatalf("expected absolutized commodity path, got %q", comm)
	}
	if !filepath.IsAbs(storePath) || !strings.HasSuffix(storePath, "rel_storage") {
		t.Fatalf("expected absolutized storage path, got %q", storePath)
	}
}
