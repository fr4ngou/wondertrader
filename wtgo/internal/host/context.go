package host

import (
	"errors"
	"fmt"
	"math"
	"strings"
	"sync"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

var (
	ErrMainBarsAlreadyRegistered = errors.New("main bars already registered for this context")
	ErrWriteOutsideCalculate     = errors.New("order/position write is only allowed inside OnCalculate")
	ErrFutureBarDetected         = errors.New("future bar detected beyond current schedule close time")
	ErrHostAborted               = errors.New("host aborted after prior callback error")
	ErrNoEffectiveSchedule       = errors.New("no effective strategy calculation scheduled (missing DSB or empty replay window)")
)

type writeIntent struct {
	op         string // "set_position", "enter_long", "exit_long", "enter_short", "exit_short"
	stdCode    string
	qty        float64
	userTag    string
	limitPrice float64
	stopPrice  float64
}

type auditWriterFunc func(mode cta.RunMode, curDate, curTime uint32, op, stdCode string, qty float64, userTag string, lp, sp float64, blocked bool)

type contextImpl struct {
	mu sync.Mutex

	handle  uint64
	mode    cta.RunMode
	backend porter.BacktestBackend
	dedup   *BarDeduplicator
	statsMu *sync.Mutex
	stats   *cta.HostStats
	rules   map[string]cta.CommodityRule

	mainKey        *cta.SeriesKey
	mainRegistered bool

	inCalculate   bool
	curDate       uint32
	curTime       uint32
	pendingWrites []writeIntent

	lastMainBar   cta.Bar
	mainBarsReady bool
	mainReadySent bool

	onError   func(error)
	hasFailed func() bool
	onAudit   auditWriterFunc

	allowWriteFn      func() bool
	allocMode         bool
	allocCode         string
	allocPosFn        func(stdCode string) float64
	onMainBarsReady   func()
	onCalcEndFn       func(curDate, curTime uint32, skipped bool, err error, targetShares *int, lastClose float64, lastBarLabel uint64, mainReady bool)
	onDecisionBlocked func(op, stdCode string, qty float64, reason string)
	onMarket          func()
	onCalcTick        func(curDate, curTime uint32, lastClose float64)
}

func newContextImpl(
	handle uint64,
	mode cta.RunMode,
	backend porter.BacktestBackend,
	statsMu *sync.Mutex,
	stats *cta.HostStats,
	rules map[string]cta.CommodityRule,
	onError func(error),
	hasFailed func() bool,
) *contextImpl {
	return &contextImpl{
		handle:    handle,
		mode:      mode,
		backend:   backend,
		dedup:     NewBarDeduplicator(),
		statsMu:   statsMu,
		stats:     stats,
		rules:     rules,
		onError:   onError,
		hasFailed: hasFailed,
	}
}

func (c *contextImpl) withStats(fn func(*cta.HostStats)) {
	if c.stats == nil {
		return
	}
	if c.statsMu != nil {
		c.statsMu.Lock()
		defer c.statsMu.Unlock()
	}
	fn(c.stats)
}

func (c *contextImpl) Handle() uint64    { return c.handle }
func (c *contextImpl) Mode() cta.RunMode { return c.mode }

func (c *contextImpl) RegisterMainBars(stdCode, period string, warmupCount uint32) ([]cta.Bar, error) {
	key, err := cta.MakeSeriesKey(stdCode, period)
	if err != nil {
		return nil, err
	}
	c.mu.Lock()
	if c.mainRegistered {
		existing := *c.mainKey
		c.mu.Unlock()
		return nil, fmt.Errorf("%w: existing=%s requested=%s", ErrMainBarsAlreadyRegistered, existing, key)
	}
	c.mainKey = &key
	c.mainRegistered = true
	c.mu.Unlock()

	bars, err := c.backend.GetBars(c.handle, key.WTCode(), key.Period, warmupCount, true)
	if err != nil {
		return nil, err
	}
	if err := validateMonotonic(key, bars); err != nil {
		return nil, err
	}
	var readyFn func()
	if len(bars) > 0 {
		lastBar := bars[len(bars)-1]
		if lastBar.CloseTime == 0 {
			lastBar.CloseTime = cta.BarCloseTime(key.Period, lastBar.Date, lastBar.RawTime)
		}
		c.dedup.Seed(key, lastBar.CloseTime)
		c.mu.Lock()
		c.lastMainBar = lastBar
		c.mainBarsReady = true
		if !c.mainReadySent {
			c.mainReadySent = true
			readyFn = c.onMainBarsReady
		}
		c.mu.Unlock()
	}
	if err := c.backend.SubBarEvents(c.handle, key.WTCode(), key.Period); err != nil {
		return nil, err
	}
	if readyFn != nil {
		readyFn()
	}
	return cloneBars(bars), nil
}

func (c *contextImpl) GetBars(stdCode, period string, count uint32) ([]cta.Bar, error) {
	key, err := cta.MakeSeriesKey(stdCode, period)
	if err != nil {
		return nil, err
	}
	c.mu.Lock()
	isMain := c.mainRegistered && c.mainKey != nil && *c.mainKey == key
	inCalc := c.inCalculate
	curDate := c.curDate
	curTime := c.curTime
	c.mu.Unlock()

	bars, err := c.backend.GetBars(c.handle, key.WTCode(), key.Period, count, isMain)
	if err != nil {
		return nil, err
	}
	if err := validateMonotonic(key, bars); err != nil {
		return nil, err
	}
	if inCalc && len(bars) > 0 {
		cutoff := cta.ScheduleCloseTime(key.Period, curDate, curTime)
		for _, b := range bars {
			if b.CloseTime > cutoff {
				c.withStats(func(s *cta.HostStats) { s.FutureBarViolations++ })
				return nil, fmt.Errorf("%w: series=%s bar=%d schedule=%d", ErrFutureBarDetected, key, b.CloseTime, cutoff)
			}
		}
	}
	return cloneBars(bars), nil
}

func (c *contextImpl) GetTicks(stdCode string, count uint32) ([]cta.Tick, error) {
	ticks, err := c.backend.GetTicks(c.handle, stdCode, count)
	if err != nil {
		return nil, err
	}
	if len(ticks) == 0 {
		return nil, nil
	}
	dst := make([]cta.Tick, len(ticks))
	copy(dst, ticks)
	return dst, nil
}

func (c *contextImpl) SubTicks(stdCode string) error {
	return c.backend.SubTicks(c.handle, stdCode)
}

func (c *contextImpl) GetPosition(stdCode string, onlyValid bool, openTag string) float64 {
	if c.allocMode {
		if openTag != "" {
			c.recordError(fmt.Errorf("openTag not supported in allocation mode: %s", openTag))
			return 0
		}
		if strings.TrimSpace(c.allocCode) == "" {
			c.recordError(errors.New("allocation mode requires non-empty allocCode"))
			return 0
		}
		if c.allocPosFn != nil {
			if !c.matchesAllocCode(stdCode) {
				return 0
			}
			pos := c.allocPosFn(stdCode)
			return pos
		}
	}
	return c.backend.GetPosition(c.handle, stdCode, onlyValid, openTag)
}
func (c *contextImpl) GetAllPositions() map[string]float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetAllPositions not supported in allocation mode"))
		return nil
	}
	return c.backend.GetAllPositions(c.handle)
}
func (c *contextImpl) GetPositionAvgPx(stdCode string) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetPositionAvgPx not supported in allocation mode"))
		return 0
	}
	return c.backend.GetPositionAvgPx(c.handle, stdCode)
}
func (c *contextImpl) GetPositionProfit(stdCode string) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetPositionProfit not supported in allocation mode"))
		return 0
	}
	return c.backend.GetPositionProfit(c.handle, stdCode)
}
func (c *contextImpl) GetDetailEnterTime(stdCode, openTag string) uint64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetDetailEnterTime not supported in allocation mode"))
		return 0
	}
	return c.backend.GetDetailEnterTime(c.handle, stdCode, openTag)
}
func (c *contextImpl) GetDetailCost(stdCode, openTag string) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetDetailCost not supported in allocation mode"))
		return 0
	}
	return c.backend.GetDetailCost(c.handle, stdCode, openTag)
}
func (c *contextImpl) GetDetailProfit(stdCode, openTag string, flag int) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetDetailProfit not supported in allocation mode"))
		return 0
	}
	return c.backend.GetDetailProfit(c.handle, stdCode, openTag, flag)
}
func (c *contextImpl) GetFirstEnterTime(stdCode string) uint64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetFirstEnterTime not supported in allocation mode"))
		return 0
	}
	return c.backend.GetFirstEnterTime(c.handle, stdCode)
}
func (c *contextImpl) GetLastEnterTime(stdCode string) uint64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetLastEnterTime not supported in allocation mode"))
		return 0
	}
	return c.backend.GetLastEnterTime(c.handle, stdCode)
}
func (c *contextImpl) GetLastExitTime(stdCode string) uint64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetLastExitTime not supported in allocation mode"))
		return 0
	}
	return c.backend.GetLastExitTime(c.handle, stdCode)
}
func (c *contextImpl) GetLastEnterPrice(stdCode string) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetLastEnterPrice not supported in allocation mode"))
		return 0
	}
	return c.backend.GetLastEnterPrice(c.handle, stdCode)
}
func (c *contextImpl) GetLastEnterTag(stdCode string) string {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetLastEnterTag not supported in allocation mode"))
		return ""
	}
	return c.backend.GetLastEnterTag(c.handle, stdCode)
}
func (c *contextImpl) GetFundData(flag int) float64 {
	if c.allocMode {
		c.recordError(fmt.Errorf("GetFundData not supported in allocation mode"))
		return 0
	}
	return c.backend.GetFundData(c.handle, flag)
}
func (c *contextImpl) GetPrice(stdCode string) float64           { return c.backend.GetPrice(stdCode) }
func (c *contextImpl) GetDayPrice(stdCode string, flag int) float64 { return c.backend.GetDayPrice(stdCode, flag) }
func (c *contextImpl) GetRawStdCode(stdCode string) string       { return c.backend.GetRawStdCode(stdCode) }
func (c *contextImpl) GetDate() uint32                           { return c.backend.GetDate() }
func (c *contextImpl) GetTime() uint32                           { return c.backend.GetTime() }
func (c *contextImpl) GetTradingDate() uint32                    { return c.backend.GetTradingDate() }

func (c *contextImpl) SetTargetPosition(stdCode string, targetQty float64, userTag string) error {
	sym, _, err := cta.ParseStdCode(stdCode)
	if err != nil {
		return err
	}
	if math.IsNaN(targetQty) || math.IsInf(targetQty, 0) {
		return fmt.Errorf("invalid targetQty %v for %s", targetQty, stdCode)
	}
	if c.aborted() {
		return ErrHostAborted
	}
	c.mu.Lock()
	inCalc := c.inCalculate
	c.mu.Unlock()
	if !inCalc {
		return fmt.Errorf("%w: %s -> %v", ErrWriteOutsideCalculate, stdCode, targetQty)
	}

	if c.allocMode {
		if targetQty < 0 {
			return fmt.Errorf("short position %v disallowed in allocation mode for %s", targetQty, stdCode)
		}
		if strings.TrimSpace(c.allocCode) == "" {
			return errors.New("allocation mode requires non-empty allocCode")
		}
		if !c.matchesAllocCode(stdCode) {
			return fmt.Errorf("set_position symbol %s disallowed (allocated=%s)", sym, c.allocCode)
		}
	}

	if rule, ok := lookupRule(c.rules, sym); ok {
		if rule.LongOnly && targetQty < 0 {
			return fmt.Errorf("short position %v disallowed on long-only symbol %s", targetQty, stdCode)
		}
		if rule.MinLots > 0 && targetQty != 0 {
			rounded := math.Round(targetQty)
			if math.Abs(targetQty-rounded) > 1e-6 {
				return fmt.Errorf("targetQty %v must be integer for %s", targetQty, stdCode)
			}
			if int64(math.Abs(rounded))%int64(rule.MinLots) != 0 {
				return fmt.Errorf("targetQty %v not aligned to minLots=%d for %s", targetQty, rule.MinLots, stdCode)
			}
			curPos := c.GetPosition(stdCode, false, "")
			if c.aborted() {
				return ErrHostAborted
			}
			if curPos > 0 && targetQty < curPos {
				delta := curPos - targetQty
				roundedDelta := math.Round(delta)
				if math.Abs(delta-roundedDelta) > 1e-6 || int64(roundedDelta)%int64(rule.MinLots) != 0 {
					return fmt.Errorf("sell delta %v (from %v to %v) not aligned to minLots=%d for %s", delta, curPos, targetQty, rule.MinLots, stdCode)
				}
			}
		}
	}

	c.mu.Lock()
	c.pendingWrites = append(c.pendingWrites, writeIntent{
		op:      "set_position",
		stdCode: stdCode,
		qty:     targetQty,
		userTag: userTag,
	})
	c.mu.Unlock()
	return nil
}

func (c *contextImpl) queueOp(op, stdCode string, qty float64, userTag string, lp, sp float64) error {
	sym, _, err := cta.ParseStdCode(stdCode)
	if err != nil {
		return err
	}
	if math.IsNaN(qty) || math.IsInf(qty, 0) || qty <= 0 {
		return fmt.Errorf("invalid qty %v for %s (%s)", qty, op, stdCode)
	}
	if math.IsNaN(lp) || math.IsInf(lp, 0) || lp < 0 || math.IsNaN(sp) || math.IsInf(sp, 0) || sp < 0 {
		return fmt.Errorf("invalid price lp=%v sp=%v for %s (%s)", lp, sp, op, stdCode)
	}
	if c.aborted() {
		return ErrHostAborted
	}
	if c.allocMode {
		if op == "enter_short" || op == "exit_short" {
			return fmt.Errorf("%s disallowed in allocation mode for %s", op, stdCode)
		}
		if lp != 0 || sp != 0 {
			return fmt.Errorf("conditional limit/stop prices are not supported in allocation mode (op=%s stdCode=%s lp=%v sp=%v)", op, stdCode, lp, sp)
		}
		if strings.TrimSpace(c.allocCode) == "" {
			return errors.New("allocation mode requires non-empty allocCode")
		}
		if !c.matchesAllocCode(stdCode) {
			return fmt.Errorf("%s symbol %s disallowed (allocated=%s)", op, sym, c.allocCode)
		}
	}
	if rule, ok := lookupRule(c.rules, sym); ok {
		if rule.LongOnly && (op == "enter_short" || op == "exit_short") {
			return fmt.Errorf("%s disallowed on long-only symbol %s", op, stdCode)
		}
		if rule.MinLots > 0 {
			isFullLongExit := false
			if op == "exit_long" {
				curPos := c.GetPosition(stdCode, false, "")
				if c.aborted() {
					return ErrHostAborted
				}
				if curPos > 0 && math.Abs(qty-curPos) <= 1e-9 {
					isFullLongExit = true
				}
			}
			if !isFullLongExit {
				rounded := math.Round(qty)
				if math.Abs(qty-rounded) > 1e-6 || int64(rounded)%int64(rule.MinLots) != 0 {
					return fmt.Errorf("%s qty %v not aligned to minLots=%d for %s", op, qty, rule.MinLots, stdCode)
				}
			}
		}
	}
	c.mu.Lock()
	inCalc := c.inCalculate
	if inCalc {
		c.pendingWrites = append(c.pendingWrites, writeIntent{
			op:         op,
			stdCode:    stdCode,
			qty:        qty,
			userTag:    userTag,
			limitPrice: lp,
			stopPrice:  sp,
		})
	}
	c.mu.Unlock()
	if !inCalc {
		return fmt.Errorf("%w: %s %s -> %v", ErrWriteOutsideCalculate, op, stdCode, qty)
	}
	return nil
}

func (c *contextImpl) EnterLong(stdCode string, qty float64, userTag string, lp, sp float64) error {
	return c.queueOp("enter_long", stdCode, qty, userTag, lp, sp)
}
func (c *contextImpl) ExitLong(stdCode string, qty float64, userTag string, lp, sp float64) error {
	return c.queueOp("exit_long", stdCode, qty, userTag, lp, sp)
}
func (c *contextImpl) EnterShort(stdCode string, qty float64, userTag string, lp, sp float64) error {
	return c.queueOp("enter_short", stdCode, qty, userTag, lp, sp)
}
func (c *contextImpl) ExitShort(stdCode string, qty float64, userTag string, lp, sp float64) error {
	return c.queueOp("exit_short", stdCode, qty, userTag, lp, sp)
}

func (c *contextImpl) SetChartKline(stdCode, period string) {
	c.backend.SetChartKline(c.handle, stdCode, period)
}
func (c *contextImpl) AddChartMark(price float64, icon, tag string) {
	c.backend.AddChartMark(c.handle, price, icon, tag)
}
func (c *contextImpl) RegisterIndex(idxName string, indexType uint32) {
	c.backend.RegisterIndex(c.handle, idxName, indexType)
}
func (c *contextImpl) RegisterIndexLine(idxName, lineName string, lineType uint32) bool {
	return c.backend.RegisterIndexLine(c.handle, idxName, lineName, lineType)
}
func (c *contextImpl) AddIndexBaseline(idxName, lineName string, val float64) bool {
	return c.backend.AddIndexBaseline(c.handle, idxName, lineName, val)
}
func (c *contextImpl) SetIndexValue(idxName, lineName string, val float64) bool {
	return c.backend.SetIndexValue(c.handle, idxName, lineName, val)
}

func (c *contextImpl) Log(level cta.LogLevel, msg string) {
	c.backend.LogText(c.handle, level, msg)
}
func (c *contextImpl) LoadUserData(key, defVal string) string {
	return c.backend.LoadUserData(c.handle, key, defVal)
}
func (c *contextImpl) SaveUserData(key, val string) {
	c.backend.SaveUserData(c.handle, key, val)
}

func (c *contextImpl) handleTickEvent(strategy cta.Strategy, stdCode string, tick cta.Tick) {
	if c.aborted() {
		c.withStats(func(s *cta.HostStats) { s.SuppressedAfterError++ })
		return
	}
	c.withStats(func(s *cta.HostStats) { s.TickEvents++ })
	c.mu.Lock()
	onMkt := c.onMarket
	c.mu.Unlock()
	if onMkt != nil {
		onMkt()
	}
	if ts, ok := strategy.(cta.TickAwareStrategy); ok {
		if err := ts.OnTick(c, stdCode, tick); err != nil {
			c.recordError(err)
		}
	}
}

func (c *contextImpl) handleCondTriggered(strategy cta.Strategy, stdCode string, target, price float64, userTag string) {
	if c.aborted() {
		c.withStats(func(s *cta.HostStats) { s.SuppressedAfterError++ })
		return
	}
	if cs, ok := strategy.(cta.CondTriggerAwareStrategy); ok {
		if err := cs.OnCondTriggered(c, stdCode, target, price, userTag); err != nil {
			c.recordError(err)
		}
	}
}

func (c *contextImpl) handleBarEvent(strategy cta.Strategy, stdCode, period string, bar cta.Bar) {
	if c.aborted() {
		c.withStats(func(s *cta.HostStats) { s.SuppressedAfterError++ })
		return
	}
	key, err := cta.MakeSeriesKey(stdCode, period)
	if err != nil {
		c.recordError(err)
		return
	}
	bar.CloseTime = cta.BarCloseTime(key.Period, bar.Date, bar.RawTime)
	switch c.dedup.CheckAndAdvance(key, bar.CloseTime) {
	case BarDuplicate:
		c.withStats(func(s *cta.HostStats) { s.DuplicateBars++ })
		c.backend.LogText(c.handle, cta.LogDebug, fmt.Sprintf("duplicate bar dropped: %s @ %d", key, bar.CloseTime))
		return
	case BarLate:
		c.withStats(func(s *cta.HostStats) { s.LateBars++ })
		c.backend.LogText(c.handle, cta.LogWarn, fmt.Sprintf("late bar dropped: %s @ %d", key, bar.CloseTime))
		return
	case BarAccept:
		c.withStats(func(s *cta.HostStats) { s.BarEventsAccepted++ })
		var readyFn func()
		c.mu.Lock()
		if c.mainRegistered && c.mainKey != nil && *c.mainKey == key {
			c.lastMainBar = bar
			c.mainBarsReady = true
			if !c.mainReadySent {
				c.mainReadySent = true
				readyFn = c.onMainBarsReady
			}
		}
		onMkt := c.onMarket
		c.mu.Unlock()
		if readyFn != nil {
			readyFn()
		}
		if onMkt != nil {
			onMkt()
		}
		if err := strategy.OnBar(c, key, bar); err != nil {
			c.recordError(err)
		}
	}
}

func (c *contextImpl) handleCalculate(strategy cta.Strategy, curDate, curTime uint32) {
	if c.aborted() {
		c.withStats(func(s *cta.HostStats) { s.SuppressedAfterError++ })
		return
	}
	c.mu.Lock()
	mainKey := c.mainKey
	c.mu.Unlock()

	if mainKey != nil {
		expected := cta.ScheduleCloseTime(mainKey.Period, curDate, curTime)
		last, hasLast := c.dedup.LastClosed(*mainKey)
		if !hasLast || last < expected {
			c.withStats(func(s *cta.HostStats) { s.MissingBackfillAttempts++ })
			bars, err := c.backend.GetBars(c.handle, mainKey.WTCode(), mainKey.Period, 2, true)
			if err != nil {
				c.recordError(err)
				return
			}
			recovered := false
			for _, b := range bars {
				b.CloseTime = cta.BarCloseTime(mainKey.Period, b.Date, b.RawTime)
				if b.CloseTime == expected {
					c.withStats(func(s *cta.HostStats) { s.MissingBackfillHits++ })
					c.handleBarEvent(strategy, mainKey.WTCode(), mainKey.Period, b)
					recovered = true
					break
				}
			}
			if !recovered {
				c.withStats(func(s *cta.HostStats) { s.MissingTurnsSkipped++ })
				c.backend.LogText(c.handle, cta.LogWarn, fmt.Sprintf("missing bar %s @ %d after 1 local backfill, skipping turn", *mainKey, expected))
				c.invokeCalcEnd(curDate, curTime, true, nil, nil)
				return
			}
			if c.aborted() {
				c.withStats(func(s *cta.HostStats) { s.SuppressedAfterError++ })
				return
			}
		}
	}

	c.mu.Lock()
	c.inCalculate = true
	c.curDate = curDate
	c.curTime = curTime
	c.pendingWrites = c.pendingWrites[:0]
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		c.inCalculate = false
		c.pendingWrites = c.pendingWrites[:0]
		c.mu.Unlock()
	}()

	c.withStats(func(s *cta.HostStats) { s.CalcCalls++ })
	calcErr := strategy.OnCalculate(c, curDate, curTime)

	c.mu.Lock()
	intents := make([]writeIntent, len(c.pendingWrites))
	copy(intents, c.pendingWrites)
	c.pendingWrites = c.pendingWrites[:0]
	c.mu.Unlock()

	if calcErr != nil {
		c.recordError(calcErr)
		c.invokeCalcEnd(curDate, curTime, false, calcErr, nil)
		return
	}
	if c.aborted() {
		return
	}

	if c.allocMode {
		var targetShares *int
		if len(intents) > 0 {
			blocked := false
			reason := ""
			if c.mode == cta.ModeOnlineReadOnly {
				blocked = true
				reason = "readonly"
			} else if c.allowWriteFn != nil && !c.allowWriteFn() {
				if c.aborted() {
					return
				}
				blocked = true
				reason = "allow_write_denied"
			}
			if blocked {
				for _, it := range intents {
					c.withStats(func(s *cta.HostStats) { s.ReadOnlyBlockedWrites++ })
					if c.onAudit != nil {
						c.onAudit(c.mode, curDate, curTime, it.op, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice, true)
					}
					if c.onDecisionBlocked != nil {
						c.onDecisionBlocked(it.op, it.stdCode, it.qty, reason)
					}
				}
			} else {
				var curPos float64
				if intents[0].op != "set_position" {
					curPos = c.GetPosition(intents[0].stdCode, false, "")
					if c.aborted() {
						return
					}
				}
				for _, it := range intents {
					switch it.op {
					case "set_position":
						curPos = it.qty
					case "enter_long":
						curPos += it.qty
					case "exit_long":
						curPos = math.Max(0, curPos-it.qty)
					}
					if c.onAudit != nil {
						c.onAudit(c.mode, curDate, curTime, it.op, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice, false)
					}
					c.withStats(func(s *cta.HostStats) { s.TargetSubmissions++ })
				}
				rounded := int(math.Round(curPos))
				if rounded < 0 {
					rounded = 0
				}
				targetShares = &rounded
			}
		}
		c.invokeCalcEnd(curDate, curTime, false, nil, targetShares)
		c.invokeCalcTick(curDate, curTime)
		return
	}

	writeBlocked := false
	blockReason := ""
	if len(intents) > 0 && c.mode != cta.ModeOnlineReadOnly && c.allowWriteFn != nil {
		if !c.allowWriteFn() {
			writeBlocked = true
			blockReason = "allow_write_denied"
		}
	}

	var writeErr error
	for _, it := range intents {
		if c.aborted() {
			break
		}
		if c.mode == cta.ModeOnlineReadOnly || writeBlocked {
			c.withStats(func(s *cta.HostStats) { s.ReadOnlyBlockedWrites++ })
			if c.onAudit != nil {
				c.onAudit(c.mode, curDate, curTime, it.op, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice, true)
			}
			if c.onDecisionBlocked != nil {
				reason := blockReason
				if reason == "" {
					reason = "readonly"
				}
				c.onDecisionBlocked(it.op, it.stdCode, it.qty, reason)
			}
			c.backend.LogText(c.handle, cta.LogInfo, fmt.Sprintf("[readonly] blocked %s %s qty=%v tag=%s", it.op, it.stdCode, it.qty, it.userTag))
			continue
		}
		var err error
		switch it.op {
		case "set_position":
			err = c.backend.SetPosition(c.handle, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice)
		case "enter_long":
			err = c.backend.EnterLong(c.handle, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice)
		case "exit_long":
			err = c.backend.ExitLong(c.handle, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice)
		case "enter_short":
			err = c.backend.EnterShort(c.handle, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice)
		case "exit_short":
			err = c.backend.ExitShort(c.handle, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice)
		}
		if err != nil {
			writeErr = err
			c.recordError(err)
			break
		}
		if c.onAudit != nil {
			c.onAudit(c.mode, curDate, curTime, it.op, it.stdCode, it.qty, it.userTag, it.limitPrice, it.stopPrice, false)
		}
		c.withStats(func(s *cta.HostStats) { s.TargetSubmissions++ })
	}
	if writeErr != nil {
		c.invokeCalcEnd(curDate, curTime, false, writeErr, nil)
		return
	}
	if !c.aborted() {
		c.invokeCalcEnd(curDate, curTime, false, nil, nil)
		c.invokeCalcTick(curDate, curTime)
	}
}

func (c *contextImpl) matchesAllocCode(stdCode string) bool {
	if strings.TrimSpace(c.allocCode) == "" {
		return false
	}
	sym, _, err := cta.ParseStdCode(stdCode)
	if err != nil {
		sym = stdCode
	}
	allocSym, _, err := cta.ParseStdCode(c.allocCode)
	if err != nil {
		allocSym = c.allocCode
	}
	return sym == allocSym
}

func (c *contextImpl) invokeCalcEnd(curDate, curTime uint32, skipped bool, err error, targetShares *int) {
	c.mu.Lock()
	fn := c.onCalcEndFn
	lastClose := c.lastMainBar.Close
	lastBarLabel := c.lastMainBar.CloseTime
	mainReady := c.mainBarsReady
	c.mu.Unlock()
	if fn != nil {
		fn(curDate, curTime, skipped, err, targetShares, lastClose, lastBarLabel, mainReady)
	}
}

func (c *contextImpl) invokeCalcTick(curDate, curTime uint32) {
	c.mu.Lock()
	fn := c.onCalcTick
	lastClose := c.lastMainBar.Close
	c.mu.Unlock()
	if fn != nil {
		fn(curDate, curTime, lastClose)
	}
}

func (c *contextImpl) aborted() bool {
	return c.hasFailed != nil && c.hasFailed()
}

func (c *contextImpl) recordError(err error) {
	if c.onError != nil && err != nil {
		c.onError(err)
	}
}

func validateMonotonic(key cta.SeriesKey, bars []cta.Bar) error {
	for i := 1; i < len(bars); i++ {
		if bars[i].CloseTime <= bars[i-1].CloseTime {
			return fmt.Errorf("non-monotonic bar close times in %s: idx=%d prev=%d cur=%d", key, i, bars[i-1].CloseTime, bars[i].CloseTime)
		}
	}
	return nil
}

func cloneBars(src []cta.Bar) []cta.Bar {
	if len(src) == 0 {
		return nil
	}
	dst := make([]cta.Bar, len(src))
	copy(dst, src)
	return dst
}

func lookupRule(rules map[string]cta.CommodityRule, sym string) (cta.CommodityRule, bool) {
	if len(rules) == 0 {
		return cta.CommodityRule{}, false
	}
	if r, ok := rules[sym]; ok {
		return r, true
	}
	dot1 := -1
	dot2 := -1
	for i := 0; i < len(sym); i++ {
		if sym[i] == '.' {
			if dot1 == -1 {
				dot1 = i
			} else {
				dot2 = i
				break
			}
		}
	}
	if dot1 > 0 && dot2 > dot1 {
		if r, ok := rules[sym[:dot2]]; ok {
			return r, true
		}
	}
	return cta.CommodityRule{}, false
}
