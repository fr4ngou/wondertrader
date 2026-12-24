package host

import (
	"os"
	"path/filepath"
	"testing"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/sel"
)

type dummyHFTStra struct{}

func (dummyHFTStra) Name() string                                             { return "hft_guard" }
func (dummyHFTStra) OnInit(ctx hft.Context) error                             { return nil }
func (dummyHFTStra) OnSessionBegin(ctx hft.Context, _ uint32) error           { return nil }
func (dummyHFTStra) OnSessionEnd(ctx hft.Context, _ uint32) error             { return nil }
func (dummyHFTStra) OnTick(ctx hft.Context, code string, _ cta.Tick) error    { _, err := ctx.Buy(code, 10, 1, "b", 0); return err }
func (dummyHFTStra) OnBar(ctx hft.Context, _, _ string, _ cta.Bar) error      { return nil }
func (dummyHFTStra) OnChannelReady(ctx hft.Context, _ string) error           { return nil }
func (dummyHFTStra) OnChannelLost(ctx hft.Context, _ string) error            { return nil }
func (dummyHFTStra) OnEntrust(hft.Context, uint32, string, bool, string, string) error { return nil }
func (dummyHFTStra) OnOrder(hft.Context, uint32, string, bool, float64, float64, float64, bool, string) error {
	return nil
}
func (dummyHFTStra) OnTrade(hft.Context, uint32, string, bool, float64, float64, string) error { return nil }

type dummySELStra struct{}

func (dummySELStra) Name() string                                          { return "sel_guard" }
func (dummySELStra) OnInit(ctx sel.Context) error                          { return nil }
func (dummySELStra) OnSessionBegin(ctx sel.Context, _ uint32) error        { return nil }
func (dummySELStra) OnSessionEnd(ctx sel.Context, _ uint32) error          { return nil }
func (dummySELStra) OnBar(ctx sel.Context, _, _ string, _ cta.Bar) error   { return nil }
func (dummySELStra) OnTick(ctx sel.Context, _ string, _ cta.Tick) error    { return nil }
func (dummySELStra) OnCalculate(ctx sel.Context, _, _ uint32) error        { return ctx.SetPosition("SSE.ETF.510300", 100, "sel") }

func TestOnlineHFTAndSELGuards(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	// HFT live broker module refusal
	fo := porter.NewFakeOnlineBackend()
	if _, err := RunOnlineHFT(fo, HFTOnlineConfig{OutDir: t.TempDir(), Mode: "sim", RawTraderModule: "TraderQMT", SkipManifestChk: true}, dummyHFTStra{}); err == nil {
		t.Fatal("expected HFT refusal for TraderQMT")
	}

	// HFT readonly blocks buy
	outH := t.TempDir()
	stopH := filepath.Join(outH, "stop-request.json")
	_ = os.WriteFile(stopH, []byte(`{}`), 0o644)
	foH := porter.NewFakeOnlineBackend()
	foH.Events = []porter.FakeEvent{{Kind: "tick", StdCode: "CFFEX.IF.HOT", Tick: cta.Tick{Price: 5000}}}
	stH, err := RunOnlineHFT(foH, HFTOnlineConfig{
		OutDir: outH, Mode: "readonly", StopRequestFile: stopH, MaxRunSeconds: 1, SkipManifestChk: true,
	}, dummyHFTStra{})
	if err != nil {
		t.Fatalf("RunOnlineHFT readonly failed: %v", err)
	}
	if stH.Stats.ReadOnlyBlockedWrites != 1 || stH.Stats.BuyCalls != 0 {
		t.Fatalf("expected 1 blocked HFT write, got %+v", stH.Stats)
	}

	// SEL readonly blocks SetPosition
	outS := t.TempDir()
	stopS := filepath.Join(outS, "stop-request.json")
	_ = os.WriteFile(stopS, []byte(`{}`), 0o644)
	foS := porter.NewFakeOnlineBackend()
	foS.Events = []porter.FakeEvent{{Kind: "calc", CurDate: 20240102, CurTime: 1500}}
	stS, err := RunOnlineSEL(foS, SELOnlineConfig{
		OutDir: outS, Mode: "readonly", StopRequestFile: stopS, MaxRunSeconds: 1, SkipManifestChk: true,
	}, dummySELStra{})
	if err != nil {
		t.Fatalf("RunOnlineSEL readonly failed: %v", err)
	}
	if stS.Stats.InitCalls != 1 || stS.Stats.CalcCalls != 1 || stS.Stats.ReadOnlyBlockedWrites != 1 || stS.Stats.TargetSubmissions != 0 || len(foS.SetPosCalls) != 0 {
		t.Fatalf("expected init=1 calc=1 blocked=1 SEL write, got stats=%+v calls=%+v", stS.Stats, foS.SetPosCalls)
	}
}

type fakeHFTBt struct {
	cb porter.Callbacks
}

func (f *fakeHFTBt) Load(string) error                              { return nil }
func (f *fakeHFTBt) Close() error                                   { return nil }
func (f *fakeHFTBt) Version() string                                { return "FAKE" }
func (f *fakeHFTBt) RegisterHFTCallbacks(cb porter.Callbacks) error { f.cb = cb; return nil }
func (f *fakeHFTBt) InitBacktest(string, bool, string) error        { return nil }
func (f *fakeHFTBt) ConfigBacktest(string, bool) error              { return nil }
func (f *fakeHFTBt) SetTimeRange(uint64, uint64) error              { return nil }
func (f *fakeHFTBt) EnableTick(bool) error                          { return nil }
func (f *fakeHFTBt) InitHFTMocker(string, bool) (uint64, error)     { return 1, nil }
func (f *fakeHFTBt) RunBacktest(bool, bool) error {
	if f.cb.OnInit != nil {
		f.cb.OnInit(1)
	}
	if f.cb.OnEvent != nil {
		f.cb.OnEvent(porter.EventBacktestEnd, 0, 0)
	}
	return nil
}
func (f *fakeHFTBt) ReleaseBacktest() error                               { return nil }
func (f *fakeHFTBt) HFTGetPosition(uint64, string, bool) float64          { return 0 }
func (f *fakeHFTBt) HFTGetPositionProfit(uint64, string) float64          { return 0 }
func (f *fakeHFTBt) HFTGetPositionAvgPx(uint64, string) float64           { return 0 }
func (f *fakeHFTBt) HFTGetUndone(uint64, string) float64                  { return 0 }
func (f *fakeHFTBt) HFTGetPrice(string) float64                           { return 0 }
func (f *fakeHFTBt) HFTGetDate() uint32                                   { return 0 }
func (f *fakeHFTBt) HFTGetTime() uint32                                   { return 0 }
func (f *fakeHFTBt) HFTGetSecs() uint32                                   { return 0 }
func (f *fakeHFTBt) HFTGetBars(uint64, string, string, uint32) ([]cta.Bar, error) {
	return nil, nil
}
func (f *fakeHFTBt) HFTGetTicks(uint64, string, uint32) ([]cta.Tick, error) { return nil, nil }
func (f *fakeHFTBt) HFTGetOrdQue(uint64, string, uint32) ([]cta.OrdQue, error) {
	return nil, nil
}
func (f *fakeHFTBt) HFTGetOrdDtl(uint64, string, uint32) ([]cta.OrdDtl, error) {
	return nil, nil
}
func (f *fakeHFTBt) HFTGetTrans(uint64, string, uint32) ([]cta.Trans, error) { return nil, nil }
func (f *fakeHFTBt) HFTSubTicks(uint64, string) error                        { return nil }
func (f *fakeHFTBt) HFTSubOrdQue(uint64, string) error                       { return nil }
func (f *fakeHFTBt) HFTSubOrdDtl(uint64, string) error                       { return nil }
func (f *fakeHFTBt) HFTSubTrans(uint64, string) error                        { return nil }
func (f *fakeHFTBt) HFTBuy(uint64, string, float64, float64, string, int) ([]uint32, error) {
	return nil, nil
}
func (f *fakeHFTBt) HFTSell(uint64, string, float64, float64, string, int) ([]uint32, error) {
	return nil, nil
}
func (f *fakeHFTBt) HFTCancel(uint64, uint32) bool                       { return false }
func (f *fakeHFTBt) HFTCancelAll(uint64, string, bool) ([]uint32, error) { return nil, nil }
func (f *fakeHFTBt) HFTLogText(uint64, cta.LogLevel, string)             {}
func (f *fakeHFTBt) HFTLoadUserData(uint64, string, string) string       { return "" }
func (f *fakeHFTBt) HFTSaveUserData(uint64, string, string)              {}

type fakeSELBt struct {
	cb porter.Callbacks
}

func (f *fakeSELBt) Load(string) error                              { return nil }
func (f *fakeSELBt) Close() error                                   { return nil }
func (f *fakeSELBt) Version() string                                { return "FAKE" }
func (f *fakeSELBt) RegisterSELCallbacks(cb porter.Callbacks) error { f.cb = cb; return nil }
func (f *fakeSELBt) InitBacktest(string, bool, string) error        { return nil }
func (f *fakeSELBt) ConfigBacktest(string, bool) error              { return nil }
func (f *fakeSELBt) SetTimeRange(uint64, uint64) error              { return nil }
func (f *fakeSELBt) EnableTick(bool) error                          { return nil }
func (f *fakeSELBt) InitSELMocker(string, uint32, uint32, string, string, string, int32, bool) (uint64, error) {
	return 1, nil
}
func (f *fakeSELBt) RunBacktest(bool, bool) error {
	if f.cb.OnInit != nil {
		f.cb.OnInit(1)
	}
	if f.cb.OnEvent != nil {
		f.cb.OnEvent(porter.EventBacktestEnd, 0, 0)
	}
	return nil
}
func (f *fakeSELBt) ReleaseBacktest() error                                { return nil }
func (f *fakeSELBt) SELGetPosition(uint64, string, bool, string) float64   { return 0 }
func (f *fakeSELBt) SELSetPosition(uint64, string, float64, string) error  { return nil }
func (f *fakeSELBt) SELGetAllPositions(uint64) map[string]float64          { return nil }
func (f *fakeSELBt) SELGetPrice(string) float64                            { return 0 }
func (f *fakeSELBt) SELGetDayPrice(string, int) float64                    { return 0 }
func (f *fakeSELBt) SELGetFundData(uint64, int) float64                    { return 0 }
func (f *fakeSELBt) SELGetDate() uint32                                    { return 0 }
func (f *fakeSELBt) SELGetTime() uint32                                    { return 0 }
func (f *fakeSELBt) SELGetTradingDate() uint32                             { return 0 }
func (f *fakeSELBt) SELGetBars(uint64, string, string, uint32) ([]cta.Bar, error) {
	return nil, nil
}
func (f *fakeSELBt) SELGetTicks(uint64, string, uint32) ([]cta.Tick, error) { return nil, nil }
func (f *fakeSELBt) SELSubTicks(uint64, string) error                       { return nil }
func (f *fakeSELBt) SELLogText(uint64, cta.LogLevel, string)                {}
func (f *fakeSELBt) SELLoadUserData(uint64, string, string) string          { return "" }
func (f *fakeSELBt) SELSaveUserData(uint64, string, string)                 {}

func TestHFTAndSELRejectEmptySchedule(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	if _, err := RunHFTBacktest(&fakeHFTBt{}, HFTBacktestConfig{OutDir: t.TempDir(), SkipManifestChk: true}, dummyHFTStra{}); err == nil {
		t.Fatal("expected error when HFT backtest receives 0 ticks")
	}
	if _, err := RunSELBacktest(&fakeSELBt{}, SELBacktestConfig{OutDir: t.TempDir(), SkipManifestChk: true}, dummySELStra{}); err == nil {
		t.Fatal("expected error when SEL backtest executes 0 scheduled calcs")
	}
}
