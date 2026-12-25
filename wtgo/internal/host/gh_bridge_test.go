package host

import (
	"errors"
	"strings"
	"sync"
	"testing"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
)

func TestAllocModeUnsupportedQueryAPIs(t *testing.T) {
	fb := porter.NewFakeBackend()
	var (
		mu   sync.Mutex
		errs []error
	)
	recordErr := func(err error) {
		mu.Lock()
		errs = append(errs, err)
		mu.Unlock()
	}
	hasFailed := func() bool { return false }

	gctx := NewGHBacktestCTAContext(1, fb, &mu, &cta.HostStats{}, nil, recordErr, hasFailed, GHContextHooks{
		AllocMode: true,
		AllocCode: "SSE.ETF.510300",
		AllocPosFn: func(string) float64 {
			return 100
		},
	})
	ctx := gctx.Context()

	if got := ctx.GetAllPositions(); got != nil {
		t.Fatalf("expected nil from GetAllPositions, got %v", got)
	}
	if got := ctx.GetPositionAvgPx("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetPositionAvgPx, got %v", got)
	}
	if got := ctx.GetPositionProfit("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetPositionProfit, got %v", got)
	}
	if got := ctx.GetDetailEnterTime("SSE.ETF.510300", "tag"); got != 0 {
		t.Fatalf("expected 0 from GetDetailEnterTime, got %v", got)
	}
	if got := ctx.GetDetailCost("SSE.ETF.510300", "tag"); got != 0 {
		t.Fatalf("expected 0 from GetDetailCost, got %v", got)
	}
	if got := ctx.GetDetailProfit("SSE.ETF.510300", "tag", 0); got != 0 {
		t.Fatalf("expected 0 from GetDetailProfit, got %v", got)
	}
	if got := ctx.GetFirstEnterTime("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetFirstEnterTime, got %v", got)
	}
	if got := ctx.GetLastEnterTime("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetLastEnterTime, got %v", got)
	}
	if got := ctx.GetLastExitTime("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetLastExitTime, got %v", got)
	}
	if got := ctx.GetLastEnterPrice("SSE.ETF.510300"); got != 0 {
		t.Fatalf("expected 0 from GetLastEnterPrice, got %v", got)
	}
	if got := ctx.GetLastEnterTag("SSE.ETF.510300"); got != "" {
		t.Fatalf("expected empty string from GetLastEnterTag, got %q", got)
	}
	if got := ctx.GetFundData(0); got != 0 {
		t.Fatalf("expected 0 from GetFundData, got %v", got)
	}

	wantMethods := []string{
		"GetAllPositions",
		"GetPositionAvgPx",
		"GetPositionProfit",
		"GetDetailEnterTime",
		"GetDetailCost",
		"GetDetailProfit",
		"GetFirstEnterTime",
		"GetLastEnterTime",
		"GetLastExitTime",
		"GetLastEnterPrice",
		"GetLastEnterTag",
		"GetFundData",
	}
	if len(errs) != len(wantMethods) {
		t.Fatalf("expected %d recorded errors, got %d: %v", len(wantMethods), len(errs), errs)
	}
	for i, name := range wantMethods {
		if !strings.Contains(errs[i].Error(), name) {
			t.Fatalf("expected error[%d] to mention %q, got %v", i, name, errs[i])
		}
	}
}

type cancelAllSpyBackend struct {
	*porter.FakeOnlineBackend
	cancelAllCalls int
	getPosCalls    int
	buyCalls       int
	sellCalls      int
}

func (b *cancelAllSpyBackend) HFTCancelAll(uint64, string, bool) ([]uint32, error) {
	b.cancelAllCalls++
	return []uint32{1, 2}, nil
}

func (b *cancelAllSpyBackend) HFTGetPosition(uint64, string, bool) float64 {
	b.getPosCalls++
	return 100
}

func (b *cancelAllSpyBackend) HFTBuy(uint64, string, float64, float64, string, int) ([]uint32, error) {
	b.buyCalls++
	return []uint32{10}, nil
}

func (b *cancelAllSpyBackend) HFTSell(uint64, string, float64, float64, string, int) ([]uint32, error) {
	b.sellCalls++
	return []uint32{20}, nil
}

func TestGHOnlineHFTContextCancelAllBlockedAndNoDoubleValidate(t *testing.T) {
	be := &cancelAllSpyBackend{FakeOnlineBackend: porter.NewFakeOnlineBackend()}
	var (
		mu             sync.Mutex
		stats          hft.Stats
		auditBlocked   []bool
		auditOps       []string
		blockedReasons []string
		abortedFlag    bool
	)
	rules := map[string]cta.CommodityRule{
		"SSE.ETF": {LongOnly: true, MinLots: 100},
	}
	ctx := NewGHOnlineHFTContext(1, cta.ModeOnlineSim, be, &mu, &stats, rules, func() bool { return abortedFlag }, GHHFTHooks{
		AllowWriteFn: func() bool { return true },
		OnAudit: func(_ cta.RunMode, _, _ uint32, op, _ string, _ float64, _ string, _, _ float64, blocked bool) {
			auditOps = append(auditOps, op)
			auditBlocked = append(auditBlocked, blocked)
		},
		OnDecisionBlocked: func(op, _ string, _ float64, reason string) {
			blockedReasons = append(blockedReasons, op+":"+reason)
		},
	})

	ids, err := ctx.CancelAll("SSE.ETF.510300", true)
	if !errors.Is(err, ErrCancelAllDisallowed) || ids != nil {
		t.Fatalf("expected (nil, ErrCancelAllDisallowed) from blocked CancelAll, got (%v, %v)", ids, err)
	}
	if be.cancelAllCalls != 0 {
		t.Fatalf("expected backend HFTCancelAll not to be called, got %d", be.cancelAllCalls)
	}
	if stats.DisallowedCancelAlls != 1 {
		t.Fatalf("expected DisallowedCancelAlls=1, got %d", stats.DisallowedCancelAlls)
	}
	if stats.ReadOnlyBlockedWrites != 0 {
		t.Fatalf("expected ReadOnlyBlockedWrites=0 in writable mode, got %d", stats.ReadOnlyBlockedWrites)
	}
	if len(auditOps) != 1 || auditOps[0] != "hft_cancel_all" || !auditBlocked[0] {
		t.Fatalf("unexpected audit records: ops=%v blocked=%v", auditOps, auditBlocked)
	}
	if len(blockedReasons) != 1 || blockedReasons[0] != "hft_cancel_all:cancel_all_disallowed" {
		t.Fatalf("unexpected blockedReasons: %v", blockedReasons)
	}

	// Verify read-only mode CancelAll increments ReadOnlyBlockedWrites (not DisallowedCancelAlls) and returns ErrCancelAllDisallowed.
	var roStats hft.Stats
	var roBlockedReasons []string
	roCtx := NewGHOnlineHFTContext(1, cta.ModeOnlineReadOnly, be, &mu, &roStats, rules, func() bool { return false }, GHHFTHooks{
		OnDecisionBlocked: func(op, _ string, _ float64, reason string) {
			roBlockedReasons = append(roBlockedReasons, op+":"+reason)
		},
	})
	ids, err = roCtx.CancelAll("SSE.ETF.510300", false)
	if !errors.Is(err, ErrCancelAllDisallowed) || ids != nil {
		t.Fatalf("expected (nil, ErrCancelAllDisallowed) in readonly mode, got (%v, %v)", ids, err)
	}
	if roStats.ReadOnlyBlockedWrites != 1 || roStats.DisallowedCancelAlls != 0 {
		t.Fatalf("expected readonly stats ReadOnlyBlockedWrites=1 DisallowedCancelAlls=0, got %+v", roStats)
	}
	if len(roBlockedReasons) != 1 || roBlockedReasons[0] != "hft_cancel_all:readonly" {
		t.Fatalf("unexpected readonly blockedReasons: %v", roBlockedReasons)
	}

	// Verify Sell only checks getPos once (no double validateOrder).
	ids, err = ctx.Sell("SSE.ETF.510300", 3.9, 100, "exit", 0)
	if err != nil || len(ids) != 1 || ids[0] != 20 {
		t.Fatalf("expected Sell to succeed with [20], got (%v, %v)", ids, err)
	}
	if be.getPosCalls != 1 {
		t.Fatalf("expected HFTGetPosition called once during Sell validation, got %d", be.getPosCalls)
	}
	if stats.SellCalls != 1 {
		t.Fatalf("expected SellCalls=1, got %d", stats.SellCalls)
	}

	// Verify Buy returns ErrHostAborted when allowWriteFn denies after abort.
	ctxAbort := NewGHOnlineHFTContext(1, cta.ModeOnlineSim, be, &mu, &stats, rules, func() bool { return abortedFlag }, GHHFTHooks{
		AllowWriteFn: func() bool {
			abortedFlag = true
			return false
		},
	})
	if _, err := ctxAbort.Buy("SSE.ETF.510300", 3.9, 100, "enter", 0); err != ErrHostAborted {
		t.Fatalf("expected ErrHostAborted when aborted during allowWriteFn, got %v", err)
	}
}

func TestAllocModeEmptyAllocCodeFailsClosed(t *testing.T) {
	fb := porter.NewFakeBackend()
	var (
		mu       sync.Mutex
		errs     []error
		posCalls int
	)
	recordErr := func(err error) {
		mu.Lock()
		errs = append(errs, err)
		mu.Unlock()
	}
	gctx := NewGHBacktestCTAContext(1, fb, &mu, &cta.HostStats{}, nil, recordErr, func() bool { return false }, GHContextHooks{
		AllocMode: true,
		AllocCode: "   ",
		AllocPosFn: func(string) float64 {
			posCalls++
			return 500
		},
	})
	gctx.impl.mu.Lock()
	gctx.impl.inCalculate = true
	gctx.impl.mu.Unlock()

	ctx := gctx.Context()
	if got := ctx.GetPosition("SSE.ETF.510300", false, ""); got != 0 {
		t.Fatalf("expected 0 from GetPosition with empty allocCode, got %v", got)
	}
	if posCalls != 0 {
		t.Fatalf("expected allocPosFn not to be called when allocCode is empty, got %d", posCalls)
	}
	if len(errs) != 1 || !strings.Contains(errs[0].Error(), "allocCode") {
		t.Fatalf("expected recorded allocCode error from GetPosition, got %v", errs)
	}
	if err := ctx.SetTargetPosition("SSE.ETF.510300", 100, ""); err == nil || !strings.Contains(err.Error(), "allocCode") {
		t.Fatalf("expected SetTargetPosition to fail closed on empty allocCode, got %v", err)
	}
	if err := ctx.EnterLong("SSE.ETF.510300", 100, "", 0, 0); err == nil || !strings.Contains(err.Error(), "allocCode") {
		t.Fatalf("expected EnterLong to fail closed on empty allocCode, got %v", err)
	}
}
