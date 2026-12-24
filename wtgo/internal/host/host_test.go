package host

import (
	"errors"
	"strconv"
	"strings"
	"testing"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

type testStrategy struct {
	name       string
	onInit     func(cta.Context) error
	onBar      func(cta.Context, cta.SeriesKey, cta.Bar) error
	onCalc     func(cta.Context, uint32, uint32) error
	onSessEnd  func(cta.Context, uint32) error
}

func (s *testStrategy) Name() string                                       { return s.name }
func (s *testStrategy) OnInit(ctx cta.Context) error                       { if s.onInit != nil { return s.onInit(ctx) }; return nil }
func (s *testStrategy) OnSessionBegin(ctx cta.Context, td uint32) error    { return nil }
func (s *testStrategy) OnBar(ctx cta.Context, k cta.SeriesKey, b cta.Bar) error {
	if s.onBar != nil {
		return s.onBar(ctx, k, b)
	}
	return nil
}
func (s *testStrategy) OnCalculate(ctx cta.Context, d, t uint32) error {
	if s.onCalc != nil {
		return s.onCalc(ctx, d, t)
	}
	return nil
}
func (s *testStrategy) OnSessionEnd(ctx cta.Context, td uint32) error {
	if s.onSessEnd != nil {
		return s.onSessEnd(ctx, td)
	}
	return nil
}

func makeDayBar(date uint32, px float64) cta.Bar {
	return cta.Bar{
		Date:      date,
		CloseTime: uint64(date),
		Open:      px,
		High:      px + 0.1,
		Low:       px - 0.1,
		Close:     px,
		Settle:    px,
		Volume:    1000,
		Money:     1000 * px,
	}
}

func TestCallOrderAndMainRegistration(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5), makeDayBar(20240103, 3.6)}
	fb.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240104},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240104, 3.7)},
		{Kind: "calc", CurDate: 20240104, CurTime: 1500},
		{Kind: "session_end", TradingDate: 20240104},
	}

	var mainErr error
	stra := &testStrategy{
		name: "order_test",
		onInit: func(ctx cta.Context) error {
			if _, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 10); err != nil {
				return err
			}
			// Second distinct registration must fail.
			_, mainErr = ctx.RegisterMainBars("SSE.ETF.510050", "d1", 10)
			return nil
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			return ctx.SetTargetPosition("SSE.ETF.510300", 200, "sig")
		},
	}

	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		StartTime:       202401040930,
		EndTime:         202401041500,
		SkipManifestChk: true,
	}, stra)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !errors.Is(mainErr, ErrMainBarsAlreadyRegistered) {
		t.Fatalf("expected ErrMainBarsAlreadyRegistered, got %v", mainErr)
	}
	wantOrder := []string{"Load", "RegisterCallbacks", "InitBacktest", "ConfigBacktest", "SetTimeRange", "EnableTick", "InitCTAMocker", "RunBacktest", "ReleaseBacktest", "Close"}
	if strings.Join(fb.CallOrder, ",") != strings.Join(wantOrder, ",") {
		t.Fatalf("call order mismatch:\n got: %v\nwant: %v", fb.CallOrder, wantOrder)
	}
	if len(fb.SetPosCalls) != 1 || fb.SetPosCalls[0].Qty != 200 || res.Stats.TargetSubmissions != 1 {
		t.Fatalf("expected 1 target submission of 200, got calls=%v stats=%+v", fb.SetPosCalls, res.Stats)
	}
	if !res.Stats.BacktestEndReceived {
		t.Fatal("expected BacktestEndReceived=true")
	}
}

func TestDedupBySymbolPeriodAdjustmentAndLateBar(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fb.Events = []porter.FakeEvent{
		// Same as warmup -> duplicate
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240102, 3.5)},
		// Fresh raw bar -> accept
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		// Duplicate raw bar -> drop
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		// Late raw bar -> drop
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240101, 3.4)},
		// Same timestamp but QFQ ('-') -> separate SeriesKey -> accept
		{Kind: "bar", StdCode: "SSE.ETF.510300-", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		// Same timestamp but HFQ ('+') -> separate SeriesKey -> accept
		{Kind: "bar", StdCode: "SSE.ETF.510300+", Period: "d1", Bar: makeDayBar(20240103, 7.2)},
	}

	var accepted []string
	stra := &testStrategy{
		name: "dedup_test",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onBar: func(ctx cta.Context, key cta.SeriesKey, bar cta.Bar) error {
			accepted = append(accepted, key.String())
			return nil
		},
	}

	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:        "fake",
		OutDir:             t.TempDir(),
		StorageDir:         t.TempDir(),
		SkipManifestChk:    true,
		AllowEmptySchedule: true,
	}, stra)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(accepted) != 3 || res.Stats.BarEventsAccepted != 3 {
		t.Fatalf("expected 3 accepted bars, got %v stats=%+v", accepted, res.Stats)
	}
	if res.Stats.DuplicateBars != 2 || res.Stats.LateBars != 1 {
		t.Fatalf("expected dup=2 late=1, got %+v", res.Stats)
	}
}

func TestMissingBarSingleBackfillThenSkip(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	// Fire calc for 20240103 without prior bar event (backfill hit)
	// Fire calc for 20240104 without prior bar event (backfill miss -> skip)
	fb.Events = []porter.FakeEvent{
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
		{Kind: "calc", CurDate: 20240104, CurTime: 1500},
	}
	backfillCalls := 0
	fb.OnGetBarsHook = func(stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, bool) {
		if barCnt == 2 {
			backfillCalls++
			if backfillCalls == 1 {
				return []cta.Bar{makeDayBar(20240102, 3.5), makeDayBar(20240103, 3.6)}, true
			}
			// Second missing bar still unavailable after 1 local query.
			return []cta.Bar{makeDayBar(20240103, 3.6)}, true
		}
		return nil, false
	}

	var calcDates []uint32
	stra := &testStrategy{
		name: "missing_test",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			calcDates = append(calcDates, d)
			return ctx.SetTargetPosition("SSE.ETF.510300", 100, "tag")
		},
	}

	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:        "fake",
		OutDir:             t.TempDir(),
		StorageDir:         t.TempDir(),
		SkipManifestChk:    true,
		AllowEmptySchedule: true,
	}, stra)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if backfillCalls != 2 || res.Stats.MissingBackfillAttempts != 2 || res.Stats.MissingBackfillHits != 1 || res.Stats.MissingTurnsSkipped != 1 {
		t.Fatalf("unexpected backfill stats: calls=%d stats=%+v", backfillCalls, res.Stats)
	}
	if len(calcDates) != 1 || calcDates[0] != 20240103 {
		t.Fatalf("expected only 20240103 calc to run, got %v", calcDates)
	}
}

func TestWriteOutsideCalculateRejected(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	stra := &testStrategy{
		name: "write_guard",
		onInit: func(ctx cta.Context) error {
			if _, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5); err != nil {
				return err
			}
			return ctx.SetTargetPosition("SSE.ETF.510300", 100, "illegal")
		},
	}
	_, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if !errors.Is(err, ErrWriteOutsideCalculate) {
		t.Fatalf("expected ErrWriteOutsideCalculate, got %v", err)
	}
	if len(fb.SetPosCalls) != 0 {
		t.Fatalf("expected 0 SetPosCalls, got %d", len(fb.SetPosCalls))
	}
}

func TestFutureBarRejectedAndMultiBlockPoisonedDeepCopy(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.SplitIntoBlocks = 3
	fb.AppendNullBlock = true
	fb.OmitIsLast = true
	fb.PoisonAfterReturn = true

	b1 := makeDayBar(20240102, 3.5)
	b2 := makeDayBar(20240103, 3.6)
	b3 := makeDayBar(20240104, 3.7)
	bFuture := makeDayBar(20240105, 9.9)
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{b1, b2, b3}
	fb.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: b3},
		{Kind: "calc", CurDate: 20240104, CurTime: 1500},
	}

	var retained []cta.Bar
	stra := &testStrategy{
		name: "copy_test",
		onInit: func(ctx cta.Context) error {
			bars, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 10)
			if err != nil {
				return err
			}
			retained = bars
			return nil
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			// Verify previously retained slice was NOT poisoned.
			if len(retained) != 3 || retained[0].Close != 3.5 || retained[2].Close != 3.7 {
				return errors.New("retained slice corrupted")
			}
			// Inject future bar beyond curDate -> must fail.
			fb.Bars["SSE.ETF.510300#d1"] = append(fb.Bars["SSE.ETF.510300#d1"], bFuture)
			_, err := ctx.GetBars("SSE.ETF.510300", "d1", 10)
			return err
		},
	}

	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:        "fake",
		OutDir:             t.TempDir(),
		StorageDir:         t.TempDir(),
		SkipManifestChk:    true,
		AllowEmptySchedule: true,
	}, stra)
	if !errors.Is(err, ErrFutureBarDetected) {
		t.Fatalf("expected ErrFutureBarDetected, got %v", err)
	}
	if res.Stats.FutureBarViolations != 1 {
		t.Fatalf("expected 1 future bar violation, got %+v", res.Stats)
	}
}

func TestOnCalculateErrorDiscardsPendingTargets(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fb.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
	}
	boom := errors.New("strategy boom")
	stra := &testStrategy{
		name: "err_discard",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			if err := ctx.SetTargetPosition("SSE.ETF.510300", 500, "pending"); err != nil {
				return err
			}
			return boom
		},
	}
	_, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if !errors.Is(err, boom) {
		t.Fatalf("expected boom error, got %v", err)
	}
	if len(fb.SetPosCalls) != 0 {
		t.Fatalf("expected pending targets to be discarded on error, got %v", fb.SetPosCalls)
	}
}

func TestErrorHaltsSubsequentCalcAndTargets(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fb.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240104, 3.7)},
		{Kind: "calc", CurDate: 20240104, CurTime: 1500},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240105, 3.8)},
		{Kind: "calc", CurDate: 20240105, CurTime: 1500},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240108, 3.9)},
		{Kind: "calc", CurDate: 20240108, CurTime: 1500},
		{Kind: "session_end", TradingDate: 20240108},
	}
	boom := errors.New("calc #2 failure")
	calcCount := 0
	sessEndCalled := false
	stra := &testStrategy{
		name: "halt_after_err",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			calcCount++
			if err := ctx.SetTargetPosition("SSE.ETF.510300", float64(calcCount)*100, "tag"); err != nil {
				return err
			}
			if calcCount == 2 {
				return boom
			}
			return nil
		},
		onSessEnd: func(ctx cta.Context, td uint32) error {
			sessEndCalled = true
			return nil
		},
	}
	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if !errors.Is(err, boom) {
		t.Fatalf("expected error %v, got %v", boom, err)
	}
	if calcCount != 2 || res.Stats.CalcCalls != 2 {
		t.Fatalf("expected calc to stop at 2, got calcCount=%d stats=%+v", calcCount, res.Stats)
	}
	if len(fb.SetPosCalls) != 1 || fb.SetPosCalls[0].Qty != 100 {
		t.Fatalf("expected only calc #1 target (100), got %+v", fb.SetPosCalls)
	}
	if res.Stats.SuppressedAfterError < 2 {
		t.Fatalf("expected SuppressedAfterError >= 2, got %+v", res.Stats)
	}
	if sessEndCalled {
		t.Fatal("expected strategy OnSessionEnd to be skipped after prior error")
	}
	if !res.Stats.BacktestEndReceived || !fb.Released {
		t.Fatalf("expected clean teardown, got end=%v released=%v", res.Stats.BacktestEndReceived, fb.Released)
	}
}

func TestPanicHaltsSubsequentCalcAndTargets(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fb.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240104, 3.7)},
		{Kind: "calc", CurDate: 20240104, CurTime: 1500},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240105, 3.8)},
		{Kind: "calc", CurDate: 20240105, CurTime: 1500},
		{Kind: "session_end", TradingDate: 20240105},
	}

	var savedOnPanic func(error)
	wrapped := &panicFakeBackend{FakeBackend: fb, onReg: func(cb porter.Callbacks) { savedOnPanic = cb.OnPanic }}

	calcCount := 0
	stra := &testStrategy{
		name: "halt_after_panic",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			calcCount++
			if err := ctx.SetTargetPosition("SSE.ETF.510300", float64(calcCount)*100, "tag"); err != nil {
				return err
			}
			if calcCount == 2 {
				// Simulate CGO capturePanic notifying host synchronously before returning.
				savedOnPanic(errors.New("panic in callback OnCalculate: boom"))
			}
			return nil
		},
	}
	res, err := RunBacktest(wrapped, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if err == nil || !strings.Contains(err.Error(), "panic in callback OnCalculate") {
		t.Fatalf("expected panic error, got %v", err)
	}
	if calcCount != 2 || res.Stats.CalcCalls != 2 {
		t.Fatalf("expected calc to stop at 2 after panic, got calcCount=%d stats=%+v", calcCount, res.Stats)
	}
	if len(fb.SetPosCalls) != 1 || fb.SetPosCalls[0].Qty != 100 {
		t.Fatalf("expected only calc #1 target (100), got %+v", fb.SetPosCalls)
	}
	if res.Stats.SuppressedAfterError < 2 || !res.Stats.BacktestEndReceived || !fb.Released {
		t.Fatalf("unexpected teardown state: stats=%+v released=%v", res.Stats, fb.Released)
	}
}

type panicFakeBackend struct {
	*porter.FakeBackend
	onReg func(porter.Callbacks)
}

func (p *panicFakeBackend) RegisterCallbacks(cb porter.Callbacks) error {
	if p.onReg != nil {
		p.onReg(cb)
	}
	return p.FakeBackend.RegisterCallbacks(cb)
}

func TestEmptyScheduleReturnsDiagnosticError(t *testing.T) {
	fb := porter.NewFakeBackend()
	stra := &testStrategy{
		name: "empty_sched",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
	}
	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if !errors.Is(err, ErrNoEffectiveSchedule) {
		t.Fatalf("expected ErrNoEffectiveSchedule, got %v", err)
	}
	if res.Stats.CalcCalls != 0 || !res.Stats.BacktestEndReceived || !fb.Released {
		t.Fatalf("expected clean release with 0 calcs and EVENT_BACKTEST_END, got stats=%+v released=%v", res.Stats, fb.Released)
	}
}

func TestMixedFIFOOrderAndNoMerge(t *testing.T) {
	fb := porter.NewFakeBackend()
	fb.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fb.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
	}

	var posSeenInCalc float64
	stra := &testStrategy{
		name: "fifo_mixed",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			if err := ctx.EnterLong("SSE.ETF.510300", 100, "e1", 0, 0); err != nil {
				return err
			}
			// Staged writes are NOT visible to WT reads inside the same callback.
			posSeenInCalc = ctx.GetPosition("SSE.ETF.510300", false, "")
			if err := ctx.SetTargetPosition("SSE.ETF.510300", 200, "s1"); err != nil {
				return err
			}
			if err := ctx.ExitLong("SSE.ETF.510300", 100, "x1", 0, 0); err != nil {
				return err
			}
			if err := ctx.SetTargetPosition("SSE.ETF.510300", 300, "s2"); err != nil {
				return err
			}
			return ctx.SetTargetPosition("SSE.ETF.510300", 0, "s3")
		},
	}

	res, err := RunBacktest(fb, BacktestConfig{
		LibraryPath:     "fake",
		OutDir:          t.TempDir(),
		StorageDir:      t.TempDir(),
		SkipManifestChk: true,
	}, stra)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if posSeenInCalc != 0 {
		t.Fatalf("expected GetPosition inside OnCalculate to see committed 0, got %v", posSeenInCalc)
	}
	want := []string{
		"enter_long:e1:100",
		"set_position:s1:200",
		"exit_long:x1:100",
		"set_position:s2:300",
		"set_position:s3:0",
	}
	if len(fb.SetPosCalls) != len(want) || res.Stats.TargetSubmissions != len(want) {
		t.Fatalf("expected %d FIFO calls, got calls=%+v stats=%+v", len(want), fb.SetPosCalls, res.Stats)
	}
	for i, w := range want {
		c := fb.SetPosCalls[i]
		parts := strings.Split(w, ":")
		wantQty, perr := strconv.ParseFloat(parts[2], 64)
		if perr != nil {
			t.Fatalf("bad want qty %q: %v", w, perr)
		}
		if c.Op != parts[0] || c.UserTag != parts[1] || c.Qty != wantQty {
			t.Fatalf("FIFO[%d] mismatch: got (%s,%s,%v), want %s", i, c.Op, c.UserTag, c.Qty, w)
		}
	}
}

func TestFIFOErrorDiscardAndSubmitShortCircuit(t *testing.T) {
	// Case 1: OnCalculate returns error -> discard entire mixed FIFO queue.
	fbErr := porter.NewFakeBackend()
	fbErr.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fbErr.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
	}
	straErr := &testStrategy{
		name: "fifo_err_discard",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			_ = ctx.EnterLong("SSE.ETF.510300", 100, "e1", 0, 0)
			_ = ctx.SetTargetPosition("SSE.ETF.510300", 200, "s1")
			return errors.New("calc boom")
		},
	}
	resErr, err := RunBacktest(fbErr, BacktestConfig{OutDir: t.TempDir(), SkipManifestChk: true}, straErr)
	if err == nil || !strings.Contains(err.Error(), "calc boom") {
		t.Fatalf("expected calc boom, got %v", err)
	}
	if len(fbErr.SetPosCalls) != 0 || resErr.Stats.TargetSubmissions != 0 {
		t.Fatalf("expected entire FIFO discarded on error, got calls=%+v stats=%+v", fbErr.SetPosCalls, resErr.Stats)
	}

	// Case 2: Mid-flush backend error -> short-circuit remaining writes; prefix stays submitted.
	fbSC := porter.NewFakeBackend()
	fbSC.WriteErrAt = 2
	fbSC.WriteErr = errors.New("native write failed at #2")
	fbSC.Bars["SSE.ETF.510300#d1"] = []cta.Bar{makeDayBar(20240102, 3.5)}
	fbSC.Events = []porter.FakeEvent{
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "d1", Bar: makeDayBar(20240103, 3.6)},
		{Kind: "calc", CurDate: 20240103, CurTime: 1500},
	}
	straSC := &testStrategy{
		name: "fifo_short_circuit",
		onInit: func(ctx cta.Context) error {
			_, err := ctx.RegisterMainBars("SSE.ETF.510300", "d1", 5)
			return err
		},
		onCalc: func(ctx cta.Context, d, tm uint32) error {
			_ = ctx.EnterLong("SSE.ETF.510300", 100, "e1", 0, 0)
			_ = ctx.SetTargetPosition("SSE.ETF.510300", 200, "s1")
			return ctx.ExitLong("SSE.ETF.510300", 100, "x1", 0, 0)
		},
	}
	resSC, err := RunBacktest(fbSC, BacktestConfig{OutDir: t.TempDir(), SkipManifestChk: true}, straSC)
	if err == nil || !strings.Contains(err.Error(), "native write failed at #2") {
		t.Fatalf("expected short-circuit error, got %v", err)
	}
	if len(fbSC.SetPosCalls) != 2 || fbSC.SetPosCalls[0].UserTag != "e1" || fbSC.SetPosCalls[1].UserTag != "s1" {
		t.Fatalf("expected calls [e1, s1] with x1 skipped, got %+v", fbSC.SetPosCalls)
	}
	if resSC.Stats.TargetSubmissions != 1 {
		t.Fatalf("expected TargetSubmissions=1 (prefix before failure), got %+v", resSC.Stats)
	}
}
