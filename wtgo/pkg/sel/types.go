package sel

import "wondertrader/wtgo/pkg/cta"

// Strategy defines the shared SEL cross-sectional scheduled strategy interface.
type Strategy interface {
	Name() string
	OnInit(ctx Context) error
	OnSessionBegin(ctx Context, tradingDate uint32) error
	OnSessionEnd(ctx Context, tradingDate uint32) error
	OnBar(ctx Context, stdCode, period string, bar cta.Bar) error
	OnTick(ctx Context, stdCode string, tick cta.Tick) error
	OnCalculate(ctx Context, curDate, curTime uint32) error
}

// Context exposes the read/query and target-position interface for SEL strategies.
type Context interface {
	Handle() uint64
	Mode() cta.RunMode

	SubTicks(stdCode string) error
	GetBars(stdCode, period string, count uint32) ([]cta.Bar, error)
	GetTicks(stdCode string, count uint32) ([]cta.Tick, error)

	GetPosition(stdCode string, onlyValid bool, openTag string) float64
	GetAllPositions() map[string]float64
	SetPosition(stdCode string, qty float64, userTag string) error

	GetPrice(stdCode string) float64
	GetDayPrice(stdCode string, flag int) float64
	GetFundData(flag int) float64
	GetDate() uint32
	GetTime() uint32
	GetTradingDate() uint32

	Log(level cta.LogLevel, msg string)
	LoadUserData(key, defVal string) string
	SaveUserData(key, val string)
}

// Stats summarizes SEL runtime activity.
type Stats struct {
	InitCalls             int  `json:"init_calls"`
	EngineInitEvents      int  `json:"engine_init_events"`
	SessionBeginCalls     int  `json:"session_begin_calls"`
	SessionEndCalls       int  `json:"session_end_calls"`
	TickEvents            int  `json:"tick_events"`
	BarEvents             int  `json:"bar_events"`
	CalcCalls             int  `json:"calc_calls"`
	TargetSubmissions     int  `json:"target_submissions"`
	ReadOnlyBlockedWrites int  `json:"readonly_blocked_writes"`
	SuppressedAfterError  int  `json:"suppressed_after_error"`
	BacktestEndReceived   bool `json:"backtest_end_received"`
}
