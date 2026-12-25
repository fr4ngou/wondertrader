package host

import (
	"errors"
	"fmt"
	"sync"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
)

// ErrCancelAllDisallowed is returned when an online HFT strategy invokes CancelAll on a shared account.
var ErrCancelAllDisallowed = errors.New("shared account forbids CancelAll in online mode; cancel orders by localID")

// GHContextHooks configures optional managed-host hooks on a CTA context.
type GHContextHooks struct {
	AllowWriteFn      func() bool
	AllocMode         bool
	AllocCode         string
	AllocPosFn        func(stdCode string) float64
	OnMainBarsReady   func()
	OnCalcEndFn       func(curDate, curTime uint32, skipped bool, err error, targetShares *int, lastClose float64, lastBarLabel uint64, mainReady bool)
	OnDecisionBlocked func(op, stdCode string, qty float64, reason string)
	OnMarket          func()
	OnCalcTick        func(curDate, curTime uint32, lastClose float64)
	OnAudit           func(mode cta.RunMode, curDate, curTime uint32, op, stdCode string, qty float64, userTag string, lp, sp float64, blocked bool)
}

// GHCTAContext wraps contextImpl for Guanheng-managed CTA backtest & online hosts.
type GHCTAContext struct {
	impl *contextImpl
}

func applyGHContextHooks(c *contextImpl, hooks GHContextHooks) {
	c.allowWriteFn = hooks.AllowWriteFn
	c.allocMode = hooks.AllocMode
	c.allocCode = hooks.AllocCode
	c.allocPosFn = hooks.AllocPosFn
	c.onMainBarsReady = hooks.OnMainBarsReady
	c.onCalcEndFn = hooks.OnCalcEndFn
	c.onDecisionBlocked = hooks.OnDecisionBlocked
	c.onMarket = hooks.OnMarket
	c.onCalcTick = hooks.OnCalcTick
	c.onAudit = hooks.OnAudit
}

// NewGHBacktestCTAContext constructs a managed CTA context backed by BacktestBackend.
func NewGHBacktestCTAContext(
	handle uint64,
	backend porter.BacktestBackend,
	statsMu *sync.Mutex,
	stats *cta.HostStats,
	rules map[string]cta.CommodityRule,
	onError func(error),
	hasFailed func() bool,
	hooks GHContextHooks,
) *GHCTAContext {
	c := newContextImpl(handle, cta.ModeBacktest, backend, statsMu, stats, rules, onError, hasFailed)
	applyGHContextHooks(c, hooks)
	return &GHCTAContext{impl: c}
}

// NewGHOnlineCTAContext constructs a managed CTA context backed by OnlineBackend.
func NewGHOnlineCTAContext(
	handle uint64,
	mode cta.RunMode,
	rt porter.OnlineBackend,
	statsMu *sync.Mutex,
	stats *cta.HostStats,
	rules map[string]cta.CommodityRule,
	onError func(error),
	hasFailed func() bool,
	hooks GHContextHooks,
) *GHCTAContext {
	adapter := &onlineCTABackendAdapter{rt: rt}
	c := newContextImpl(handle, mode, adapter, statsMu, stats, rules, onError, hasFailed)
	applyGHContextHooks(c, hooks)
	return &GHCTAContext{impl: c}
}

func (g *GHCTAContext) Context() cta.Context { return g.impl }

func (g *GHCTAContext) GetFundData(flag int) float64 { return g.impl.GetFundData(flag) }

func (g *GHCTAContext) HandleTickEvent(strategy cta.Strategy, stdCode string, tick cta.Tick) {
	g.impl.handleTickEvent(strategy, stdCode, tick)
}

func (g *GHCTAContext) HandleCondTriggered(strategy cta.Strategy, stdCode string, target, price float64, userTag string) {
	g.impl.handleCondTriggered(strategy, stdCode, target, price, userTag)
}

func (g *GHCTAContext) HandleBarEvent(strategy cta.Strategy, stdCode, period string, bar cta.Bar) {
	g.impl.handleBarEvent(strategy, stdCode, period, bar)
}

func (g *GHCTAContext) HandleCalculate(strategy cta.Strategy, curDate, curTime uint32) {
	g.impl.handleCalculate(strategy, curDate, curTime)
}

// GHGate wraps cbGate for graceful callback draining on shutdown.
type GHGate struct {
	gate cbGate
}

func (g *GHGate) Enter() bool       { return g.gate.enter() }
func (g *GHGate) Leave()            { g.gate.leave() }
func (g *GHGate) IsStopping() bool  { return g.gate.isStopping() }
func (g *GHGate) StopAndDrain()     { g.gate.stopAndDrain() }

// GHHFTHooks configures optional write-gating and audit hooks for managed HFT online hosts.
type GHHFTHooks struct {
	AllowWriteFn      func() bool
	OnDecisionBlocked func(op, stdCode string, qty float64, reason string)
	OnAudit           func(mode cta.RunMode, curDate, curTime uint32, op, stdCode string, qty float64, userTag string, lp, sp float64, blocked bool)
}

type ghOnlineHFTContext struct {
	*hftCtxImpl
	allowWriteFn      func() bool
	onDecisionBlocked func(op, stdCode string, qty float64, reason string)
}

func (c *ghOnlineHFTContext) canWrite(op, code string, qty, price float64, tag string) bool {
	if c.mode == cta.ModeOnlineReadOnly {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), op, code, qty, tag, price, 0, true)
		}
		if c.onDecisionBlocked != nil {
			c.onDecisionBlocked(op, code, qty, "readonly")
		}
		return false
	}
	if c.allowWriteFn != nil && !c.allowWriteFn() {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), op, code, qty, tag, price, 0, true)
		}
		if c.onDecisionBlocked != nil {
			c.onDecisionBlocked(op, code, qty, "allow_write_denied")
		}
		return false
	}
	return true
}

func (c *ghOnlineHFTContext) Buy(code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	if err := c.validateOrder("hft_buy", code, price, qty); err != nil {
		return nil, err
	}
	if !c.canWrite("hft_buy", code, qty, price, tag) {
		if c.isAborted() {
			return nil, ErrHostAborted
		}
		return nil, nil
	}
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	ids, err := c.buy(code, price, qty, tag, flag)
	if err != nil {
		return ids, err
	}
	c.withStats(func(s *hft.Stats) { s.BuyCalls++ })
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_buy", code, qty, tag, price, 0, false)
	}
	return ids, nil
}

func (c *ghOnlineHFTContext) Sell(code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	if err := c.validateOrder("hft_sell", code, price, qty); err != nil {
		return nil, err
	}
	if !c.canWrite("hft_sell", code, qty, price, tag) {
		if c.isAborted() {
			return nil, ErrHostAborted
		}
		return nil, nil
	}
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	ids, err := c.sell(code, price, qty, tag, flag)
	if err != nil {
		return ids, err
	}
	c.withStats(func(s *hft.Stats) { s.SellCalls++ })
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_sell", code, qty, tag, price, 0, false)
	}
	return ids, nil
}

func (c *ghOnlineHFTContext) Cancel(localID uint32) bool {
	if c.isAborted() {
		return false
	}
	if !c.canWrite("hft_cancel", fmt.Sprintf("%d", localID), 0, 0, "") {
		return false
	}
	return c.hftCtxImpl.Cancel(localID)
}

func (c *ghOnlineHFTContext) CancelAll(code string, isBuy bool) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	reason := "cancel_all_disallowed"
	if c.mode == cta.ModeOnlineReadOnly {
		reason = "readonly"
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
	} else {
		c.withStats(func(s *hft.Stats) { s.DisallowedCancelAlls++ })
	}
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_cancel_all", code, 0, fmt.Sprintf("isBuy=%v", isBuy), 0, 0, true)
	}
	if c.onDecisionBlocked != nil {
		c.onDecisionBlocked("hft_cancel_all", code, 0, reason)
	}
	return nil, ErrCancelAllDisallowed
}

// NewGHBacktestHFTContext constructs a managed HFT context backed by HFTBacktestBackend.
func NewGHBacktestHFTContext(
	handle uint64,
	be porter.HFTBacktestBackend,
	statsMu *sync.Mutex,
	stats *hft.Stats,
	rules map[string]cta.CommodityRule,
	aborted func() bool,
) hft.Context {
	return &hftCtxImpl{
		handle:    handle,
		mode:      cta.ModeBacktest,
		subTicks:  func(s string) error { return be.HFTSubTicks(handle, s) },
		subOrdQue: func(s string) error { return be.HFTSubOrdQue(handle, s) },
		subOrdDtl: func(s string) error { return be.HFTSubOrdDtl(handle, s) },
		subTrans:  func(s string) error { return be.HFTSubTrans(handle, s) },
		getBars:   func(s, p string, n uint32) ([]cta.Bar, error) { return be.HFTGetBars(handle, s, p, n) },
		getTicks:  func(s string, n uint32) ([]cta.Tick, error) { return be.HFTGetTicks(handle, s, n) },
		getOrdQue: func(s string, n uint32) ([]cta.OrdQue, error) { return be.HFTGetOrdQue(handle, s, n) },
		getOrdDtl: func(s string, n uint32) ([]cta.OrdDtl, error) { return be.HFTGetOrdDtl(handle, s, n) },
		getTrans:  func(s string, n uint32) ([]cta.Trans, error) { return be.HFTGetTrans(handle, s, n) },
		getPos:    func(s string, v bool) float64 { return be.HFTGetPosition(handle, s, v) },
		getProfit: func(s string) float64 { return be.HFTGetPositionProfit(handle, s) },
		getAvgPx:  func(s string) float64 { return be.HFTGetPositionAvgPx(handle, s) },
		getUndone: func(s string) float64 { return be.HFTGetUndone(handle, s) },
		getPrice:  be.HFTGetPrice,
		getDate:   be.HFTGetDate,
		getTime:   be.HFTGetTime,
		getSecs:   be.HFTGetSecs,
		buy:       func(s string, pr, q float64, t string, f int) ([]uint32, error) { return be.HFTBuy(handle, s, pr, q, t, f) },
		sell:      func(s string, pr, q float64, t string, f int) ([]uint32, error) { return be.HFTSell(handle, s, pr, q, t, f) },
		cancel:    func(id uint32) bool { return be.HFTCancel(handle, id) },
		cancelAll: func(s string, b bool) ([]uint32, error) { return be.HFTCancelAll(handle, s, b) },
		logText:   func(l cta.LogLevel, m string) { be.HFTLogText(handle, l, m) },
		loadUD:    func(k, d string) string { return be.HFTLoadUserData(handle, k, d) },
		saveUD:    func(k, v string) { be.HFTSaveUserData(handle, k, v) },
		statsMu:   statsMu,
		stats:     stats,
		rules:     rules,
		aborted:   aborted,
	}
}

// NewGHOnlineHFTContext constructs a managed HFT context backed by OnlineBackend.
func NewGHOnlineHFTContext(
	handle uint64,
	mode cta.RunMode,
	rt porter.OnlineBackend,
	statsMu *sync.Mutex,
	stats *hft.Stats,
	rules map[string]cta.CommodityRule,
	aborted func() bool,
	hooks GHHFTHooks,
) hft.Context {
	base := &hftCtxImpl{
		handle:    handle,
		mode:      mode,
		subTicks:  func(s string) error { return rt.HFTSubTicks(handle, s) },
		subOrdQue: func(s string) error { return rt.HFTSubOrdQue(handle, s) },
		subOrdDtl: func(s string) error { return rt.HFTSubOrdDtl(handle, s) },
		subTrans:  func(s string) error { return rt.HFTSubTrans(handle, s) },
		getBars:   func(s, p string, n uint32) ([]cta.Bar, error) { return rt.HFTGetBars(handle, s, p, n) },
		getTicks:  func(s string, n uint32) ([]cta.Tick, error) { return rt.HFTGetTicks(handle, s, n) },
		getOrdQue: func(s string, n uint32) ([]cta.OrdQue, error) { return rt.HFTGetOrdQue(handle, s, n) },
		getOrdDtl: func(s string, n uint32) ([]cta.OrdDtl, error) { return rt.HFTGetOrdDtl(handle, s, n) },
		getTrans:  func(s string, n uint32) ([]cta.Trans, error) { return rt.HFTGetTrans(handle, s, n) },
		getPos:    func(s string, v bool) float64 { return rt.HFTGetPosition(handle, s, v) },
		getProfit: func(s string) float64 { return rt.HFTGetPositionProfit(handle, s) },
		getAvgPx:  func(s string) float64 { return rt.HFTGetPositionAvgPx(handle, s) },
		getUndone: func(s string) float64 { return rt.HFTGetUndone(handle, s) },
		getPrice:  rt.HFTGetPrice,
		getDate:   rt.HFTGetDate,
		getTime:   rt.HFTGetTime,
		getSecs:   rt.HFTGetSecs,
		buy:       func(s string, pr, q float64, t string, f int) ([]uint32, error) { return rt.HFTBuy(handle, s, pr, q, t, f) },
		sell:      func(s string, pr, q float64, t string, f int) ([]uint32, error) { return rt.HFTSell(handle, s, pr, q, t, f) },
		cancel:    func(id uint32) bool { return rt.HFTCancel(handle, id) },
		cancelAll: func(s string, b bool) ([]uint32, error) { return rt.HFTCancelAll(handle, s, b) },
		logText:   func(l cta.LogLevel, m string) { rt.HFTLogText(handle, l, m) },
		loadUD:    func(k, d string) string { return rt.HFTLoadUserData(handle, k, d) },
		saveUD:    func(k, v string) { rt.HFTSaveUserData(handle, k, v) },
		statsMu:   statsMu,
		stats:     stats,
		rules:     rules,
		aborted:   aborted,
		onAudit:   hooks.OnAudit,
	}
	return &ghOnlineHFTContext{
		hftCtxImpl:        base,
		allowWriteFn:      hooks.AllowWriteFn,
		onDecisionBlocked: hooks.OnDecisionBlocked,
	}
}

// DefaultLogConfigYAML returns the fallback WT logcfg YAML used when none is provided.
func DefaultLogConfigYAML() string { return defaultLogCfgYAML }

// AbsLibraryIfRelativePath resolves libraryPath if it contains a path separator.
func AbsLibraryIfRelativePath(p string) (string, error) { return absLibraryIfRelativePath(p) }

// AppendJSONL appends a JSON-encoded value as one line to path.
func AppendJSONL(path string, v interface{}) { appendJSONL(path, v) }
