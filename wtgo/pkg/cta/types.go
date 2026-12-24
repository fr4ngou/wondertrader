package cta

import (
	"errors"
	"fmt"
	"strconv"
	"strings"
)

// RunMode identifies how a CTA strategy is hosted.
type RunMode uint8

const (
	ModeBacktest RunMode = iota
	ModeOnlineReadOnly
	ModeOnlineSim
)

func (m RunMode) String() string {
	switch m {
	case ModeBacktest:
		return "backtest"
	case ModeOnlineReadOnly:
		return "online_readonly"
	case ModeOnlineSim:
		return "online_sim"
	default:
		return fmt.Sprintf("unknown(%d)", m)
	}
}

// Adjustment identifies price adjustment semantics inferred from WT stdCode suffix.
type Adjustment uint8

const (
	AdjNone Adjustment = iota // raw price (no suffix)
	AdjQFQ                    // forward-adjusted (WT suffix '-')
	AdjHFQ                    // backward-adjusted (WT suffix '+')
)

func (a Adjustment) String() string {
	switch a {
	case AdjNone:
		return "none"
	case AdjQFQ:
		return "qfq"
	case AdjHFQ:
		return "hfq"
	default:
		return fmt.Sprintf("unknown(%d)", a)
	}
}

func (a Adjustment) suffix() string {
	switch a {
	case AdjQFQ:
		return "-"
	case AdjHFQ:
		return "+"
	default:
		return ""
	}
}

// LogLevel matches PorterDefs.h LOG_LEVEL_DEBUG..LOG_LEVEL_ERROR (0..3)
// used by cta_log_text (NOT top-level write_log which expects 101..104).
type LogLevel uint32

const (
	LogDebug LogLevel = 0
	LogInfo  LogLevel = 1
	LogWarn  LogLevel = 2
	LogError LogLevel = 3
)

// SeriesKey uniquely identifies a bar series across symbol, canonical period, and adjustment.
type SeriesKey struct {
	Symbol     string
	Period     string
	Adjustment Adjustment
}

// WTCode returns the WonderTrader stdCode including adjustment suffix when applicable.
func (k SeriesKey) WTCode() string {
	return k.Symbol + k.Adjustment.suffix()
}

func (k SeriesKey) String() string {
	return fmt.Sprintf("%s#%s#%s", k.Symbol, k.Period, k.Adjustment.String())
}

// IsDaily reports whether the series period is day-based (e.g., "d1", "d2").
func (k SeriesKey) IsDaily() bool {
	return len(k.Period) > 0 && k.Period[0] == 'd'
}

// ParseStdCode strips any trailing '-' / '+' adjustment marker from a WT stdCode.
func ParseStdCode(stdCode string) (string, Adjustment, error) {
	s := strings.TrimSpace(stdCode)
	if s == "" {
		return "", AdjNone, errors.New("empty stdCode")
	}
	adj := AdjNone
	last := s[len(s)-1]
	switch last {
	case '-':
		adj = AdjQFQ
		s = s[:len(s)-1]
	case '+':
		adj = AdjHFQ
		s = s[:len(s)-1]
	}
	if s == "" {
		return "", AdjNone, fmt.Errorf("invalid stdCode %q", stdCode)
	}
	return s, adj, nil
}

// NormalizePeriod enforces explicit numeric multiplier periods ("m1", "m5", "d1", etc.)
// and rejects bare "m"/"d" to prevent key mismatches between WtBtPorter and WtPorter.
func NormalizePeriod(period string) (string, error) {
	p := strings.ToLower(strings.TrimSpace(period))
	if len(p) < 2 {
		return "", fmt.Errorf("period %q must include explicit multiplier (e.g. m1, m5, d1)", period)
	}
	prefix := p[0]
	if prefix != 'm' && prefix != 'd' {
		return "", fmt.Errorf("unsupported bar period %q (expected m<N> or d<N>)", period)
	}
	n, err := strconv.Atoi(p[1:])
	if err != nil || n < 1 {
		return "", fmt.Errorf("invalid bar period multiplier in %q", period)
	}
	return fmt.Sprintf("%c%d", prefix, n), nil
}

// MakeSeriesKey parses stdCode and normalizes period into a canonical SeriesKey.
func MakeSeriesKey(stdCode, period string) (SeriesKey, error) {
	sym, adj, err := ParseStdCode(stdCode)
	if err != nil {
		return SeriesKey{}, err
	}
	norm, err := NormalizePeriod(period)
	if err != nil {
		return SeriesKey{}, err
	}
	return SeriesKey{
		Symbol:     sym,
		Period:     norm,
		Adjustment: adj,
	}, nil
}

// BarCloseTime converts WT bar (date, rawTime) fields to a comparable close timestamp:
// - daily ("d<N>"): YYYYMMDD (from date)
// - minute ("m<N>"): YYYYMMDDHHMM (rawTime + 199000000000)
func BarCloseTime(period string, date uint32, rawTime uint64) uint64 {
	if len(period) > 0 && period[0] == 'd' {
		return uint64(date)
	}
	if rawTime > 0 {
		return rawTime + 199000000000
	}
	return uint64(date) * 10000
}

// ScheduleCloseTime converts WT OnCalculate(curDate, curTime) into the same
// scale as BarCloseTime for the given period.
func ScheduleCloseTime(period string, curDate, curTime uint32) uint64 {
	if len(period) > 0 && period[0] == 'd' {
		return uint64(curDate)
	}
	return uint64(curDate)*10000 + uint64(curTime)
}

// Bar is an immutable Go value copy detached from C++ memory.
type Bar struct {
	Date      uint32
	RawTime   uint64
	CloseTime uint64
	Open      float64
	High      float64
	Low       float64
	Close     float64
	Settle    float64
	Money     float64
	Volume    float64
	Hold      float64
	Add       float64
}

// Tick is an immutable Go value copy detached from C++ memory.
type Tick struct {
	Exchg         string
	Code          string
	Price         float64
	Open          float64
	High          float64
	Low           float64
	SettlePrice   float64
	UpperLimit    float64
	LowerLimit    float64
	TotalVolume   float64
	Volume        float64
	TotalTurnover float64
	TurnOver      float64
	OpenInterest  float64
	DiffInterest  float64
	TradingDate   uint32
	ActionDate    uint32
	ActionTime    uint32
	PreClose      float64
	PreSettle     float64
	PreInterest   float64
	BidPrices     [10]float64
	AskPrices     [10]float64
	BidQty        [10]float64
	AskQty        [10]float64
}

// OrdQue is an immutable Go value copy of WTSOrdQueStruct.
type OrdQue struct {
	Exchg       string
	Code        string
	TradingDate uint32
	ActionDate  uint32
	ActionTime  uint32
	Side        uint32
	Price       float64
	OrderItems  uint32
	QSize       uint32
	Volumes     [50]uint32
}

// OrdDtl is an immutable Go value copy of WTSOrdDtlStruct.
type OrdDtl struct {
	Exchg       string
	Code        string
	TradingDate uint32
	ActionDate  uint32
	ActionTime  uint32
	Index       uint64
	Price       float64
	Volume      uint32
	Side        uint32
	OType       uint32
}

// Trans is an immutable Go value copy of WTSTransStruct.
type Trans struct {
	Exchg       string
	Code        string
	TradingDate uint32
	ActionDate  uint32
	ActionTime  uint32
	Index       int64
	TType       uint32
	Side        uint32
	Price       float64
	Volume      uint32
	AskOrder    int64
	BidOrder    int64
}

// ExtDataLoader provides external historical data callbacks to WtBtPorter / WtPorter.
type ExtDataLoader interface {
	LoadFinalHisBars(stdCode, period string) ([]Bar, bool)
	LoadRawHisBars(stdCode, period string) ([]Bar, bool)
	LoadAdjFactors(stdCode string) (dates []uint32, factors []float64, ok bool)
	LoadRawTicks(stdCode string, uDate uint32) ([]Tick, bool)
}

// Strategy is the shared CTA strategy interface for backtest and online hosts.
type Strategy interface {
	Name() string
	OnInit(ctx Context) error
	OnSessionBegin(ctx Context, tradingDate uint32) error
	OnBar(ctx Context, key SeriesKey, bar Bar) error
	OnCalculate(ctx Context, curDate, curTime uint32) error
	OnSessionEnd(ctx Context, tradingDate uint32) error
}

// TickAwareStrategy is optionally implemented by CTA strategies subscribing to ticks.
type TickAwareStrategy interface {
	Strategy
	OnTick(ctx Context, stdCode string, tick Tick) error
}

// CondTriggerAwareStrategy is optionally implemented by CTA strategies handling conditional orders.
type CondTriggerAwareStrategy interface {
	Strategy
	OnCondTriggered(ctx Context, stdCode string, target, price float64, userTag string) error
}

// Context exposes the read/query, chart, and controlled position interface for CTA strategies.
type Context interface {
	Handle() uint64
	Mode() RunMode

	// RegisterMainBars registers the main period once per strategy context (isMain=true)
	// and automatically subscribes to bar close events.
	RegisterMainBars(stdCode, period string, warmupCount uint32) ([]Bar, error)

	// GetBars fetches currently closed bars as an independent copied slice.
	GetBars(stdCode, period string, count uint32) ([]Bar, error)
	GetTicks(stdCode string, count uint32) ([]Tick, error)
	SubTicks(stdCode string) error

	GetPosition(stdCode string, onlyValid bool, openTag string) float64
	GetAllPositions() map[string]float64
	GetPositionAvgPx(stdCode string) float64
	GetPositionProfit(stdCode string) float64
	GetDetailEnterTime(stdCode, openTag string) uint64
	GetDetailCost(stdCode, openTag string) float64
	GetDetailProfit(stdCode, openTag string, flag int) float64
	GetFirstEnterTime(stdCode string) uint64
	GetLastEnterTime(stdCode string) uint64
	GetLastExitTime(stdCode string) uint64
	GetLastEnterPrice(stdCode string) float64
	GetLastEnterTag(stdCode string) string
	GetFundData(flag int) float64

	GetPrice(stdCode string) float64
	GetDayPrice(stdCode string, flag int) float64
	GetRawStdCode(stdCode string) string
	GetDate() uint32
	GetTime() uint32
	GetTradingDate() uint32

	// Controlled writes: only allowed inside OnCalculate. SetTargetPosition and all
	// Enter/Exit calls are appended to a single FIFO queue without merging or reordering,
	// and flushed sequentially in the same WT cbCalc turn if OnCalculate returns nil.
	// Note: reads inside OnCalculate (e.g. GetPosition) and SetTargetPosition's
	// MinLots delta check observe committed WT state, not earlier staged writes.
	// On backend submit error, remaining queued items are skipped and
	// already-submitted writes cannot be rolled back.
	// In ModeOnlineReadOnly, writes are intercepted and recorded to audit log in FIFO
	// order without calling native write APIs.
	SetTargetPosition(stdCode string, targetQty float64, userTag string) error
	EnterLong(stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	ExitLong(stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	EnterShort(stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	ExitShort(stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error

	// Chart & indicator output hooks
	SetChartKline(stdCode, period string)
	AddChartMark(price float64, icon, tag string)
	RegisterIndex(idxName string, indexType uint32)
	RegisterIndexLine(idxName, lineName string, lineType uint32) bool
	AddIndexBaseline(idxName, lineName string, val float64) bool
	SetIndexValue(idxName, lineName string, val float64) bool

	Log(level LogLevel, msg string)
	LoadUserData(key, defVal string) string
	SaveUserData(key, val string)
}

// CommodityRule captures minimal per-product order constraints for validation.
type CommodityRule struct {
	LongOnly bool
	MinLots  int
}

// HostStats summarizes runtime invariants and deduplication counters for a run.
type HostStats struct {
	InitCalls               int  `json:"init_calls"`
	SessionBeginCalls       int  `json:"session_begin_calls"`
	SessionEndCalls         int  `json:"session_end_calls"`
	TickEvents              int  `json:"tick_events"`
	BarEventsAccepted       int  `json:"bar_events_accepted"`
	DuplicateBars           int  `json:"duplicate_bars"`
	LateBars                int  `json:"late_bars"`
	MissingBackfillAttempts int  `json:"missing_backfill_attempts"`
	MissingBackfillHits     int  `json:"missing_backfill_hits"`
	MissingTurnsSkipped     int  `json:"missing_turns_skipped"`
	CalcCalls               int  `json:"calc_calls"`
	TargetSubmissions       int  `json:"target_submissions"`
	ReadOnlyBlockedWrites   int  `json:"readonly_blocked_writes"`
	FutureBarViolations     int  `json:"future_bar_violations"`
	SuppressedAfterError    int  `json:"suppressed_after_error"`
	BacktestEndReceived     bool `json:"backtest_end_received"`
}
