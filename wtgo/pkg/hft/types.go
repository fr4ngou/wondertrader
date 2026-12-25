package hft

import "wondertrader/wtgo/pkg/cta"

// Strategy defines the shared HFT strategy interface for WtBtPorter and WtPorter.
type Strategy interface {
	Name() string
	OnInit(ctx Context) error
	OnSessionBegin(ctx Context, tradingDate uint32) error
	OnSessionEnd(ctx Context, tradingDate uint32) error
	OnTick(ctx Context, stdCode string, tick cta.Tick) error
	OnBar(ctx Context, stdCode, period string, bar cta.Bar) error
	OnChannelReady(ctx Context, trader string) error
	OnChannelLost(ctx Context, trader string) error
	OnEntrust(ctx Context, localID uint32, stdCode string, ok bool, message, userTag string) error
	OnOrder(ctx Context, localID uint32, stdCode string, isBuy bool, totalQty, leftQty, price float64, isCanceled bool, userTag string) error
	OnTrade(ctx Context, localID uint32, stdCode string, isBuy bool, vol, price float64, userTag string) error
}

// L2Strategy is optionally implemented by HFT strategies subscribing to L2 order book feeds.
type L2Strategy interface {
	Strategy
	OnOrdQue(ctx Context, stdCode string, ordQue cta.OrdQue) error
	OnOrdDtl(ctx Context, stdCode string, ordDtl cta.OrdDtl) error
	OnTrans(ctx Context, stdCode string, trans cta.Trans) error
}

// PositionAwareStrategy is optionally implemented by online HFT strategies tracking broker positions.
type PositionAwareStrategy interface {
	Strategy
	OnPosition(ctx Context, stdCode string, isLong bool, preVol, preAvail, newVol, newAvail float64) error
}

// Context exposes the read/query, subscription, and order APIs for HFT strategies.
type Context interface {
	Handle() uint64
	Mode() cta.RunMode

	SubTicks(stdCode string) error
	SubOrdQue(stdCode string) error
	SubOrdDtl(stdCode string) error
	SubTrans(stdCode string) error

	GetBars(stdCode, period string, count uint32) ([]cta.Bar, error)
	GetTicks(stdCode string, count uint32) ([]cta.Tick, error)
	GetOrdQue(stdCode string, count uint32) ([]cta.OrdQue, error)
	GetOrdDtl(stdCode string, count uint32) ([]cta.OrdDtl, error)
	GetTrans(stdCode string, count uint32) ([]cta.Trans, error)

	GetPosition(stdCode string, onlyValid bool) float64
	GetPositionProfit(stdCode string) float64
	GetPositionAvgPx(stdCode string) float64
	GetUndone(stdCode string) float64
	GetPrice(stdCode string) float64
	GetDate() uint32
	GetTime() uint32
	GetSecs() uint32

	Buy(stdCode string, price, qty float64, userTag string, flag int) ([]uint32, error)
	Sell(stdCode string, price, qty float64, userTag string, flag int) ([]uint32, error)
	Cancel(localID uint32) bool
	CancelAll(stdCode string, isBuy bool) ([]uint32, error)

	Log(level cta.LogLevel, msg string)
	LoadUserData(key, defVal string) string
	SaveUserData(key, val string)
}

// Stats summarizes HFT callback and order activity.
type Stats struct {
	InitCalls             int  `json:"init_calls"`
	SessionBeginCalls     int  `json:"session_begin_calls"`
	SessionEndCalls       int  `json:"session_end_calls"`
	TickEvents            int  `json:"tick_events"`
	BarEvents             int  `json:"bar_events"`
	OrdQueEvents          int  `json:"ordque_events"`
	OrdDtlEvents          int  `json:"orddtl_events"`
	TransEvents           int  `json:"trans_events"`
	ChannelReadyEvents    int  `json:"channel_ready_events"`
	ChannelLostEvents     int  `json:"channel_lost_events"`
	EntrustEvents         int  `json:"entrust_events"`
	OrderEvents           int  `json:"order_events"`
	TradeEvents           int  `json:"trade_events"`
	PositionEvents        int  `json:"position_events"`
	BuyCalls              int  `json:"buy_calls"`
	SellCalls             int  `json:"sell_calls"`
	CancelCalls           int  `json:"cancel_calls"`
	ReadOnlyBlockedWrites int  `json:"readonly_blocked_writes"`
	DisallowedCancelAlls  int  `json:"disallowed_cancel_alls,omitempty"`
	SuppressedAfterError  int  `json:"suppressed_after_error"`
	BacktestEndReceived   bool `json:"backtest_end_received"`
}
