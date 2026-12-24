package porter

import "wondertrader/wtgo/pkg/cta"

// PorterDefs.h event & channel IDs.
const (
	EventEngineInit   uint32 = 1
	EventSessionBegin uint32 = 2
	EventSessionEnd   uint32 = 3
	EventEngineSchdl  uint32 = 4
	EventBacktestEnd  uint32 = 5

	ChnlEventReady uint32 = 1000
	ChnlEventLost  uint32 = 1001

	EventParserInit       uint32 = 1
	EventParserConnect    uint32 = 2
	EventParserDisconnect uint32 = 3
	EventParserRelease    uint32 = 4
)

// Callbacks receives deep-copied Go values from the native Porter layer.
// No C pointers cross this interface.
type Callbacks struct {
	OnEvent         func(evtID, curDate, curTime uint32)
	OnPanic         func(err error)
	OnInit          func(handle uint64)
	OnSessionEvent  func(handle uint64, curTDate uint32, isBegin bool)
	OnTick          func(handle uint64, stdCode string, tick cta.Tick)
	OnBar           func(handle uint64, stdCode string, period string, bar cta.Bar)
	OnCalculate     func(handle uint64, curDate, curTime uint32)
	OnCondTriggered func(handle uint64, stdCode string, target, price float64, userTag string)

	// HFT callbacks
	OnHftChannel func(handle uint64, trader string, evtID uint32)
	OnHftOrder   func(handle uint64, localID uint32, stdCode string, isBuy bool, totalQty, leftQty, price float64, isCanceled bool, userTag string)
	OnHftTrade   func(handle uint64, localID uint32, stdCode string, isBuy bool, vol, price float64, userTag string)
	OnHftEntrust func(handle uint64, localID uint32, stdCode string, ok bool, message, userTag string)
	OnHftPos     func(handle uint64, stdCode string, isLong bool, preVol, preAvail, newVol, newAvail float64)
	OnOrdQue     func(handle uint64, stdCode string, ordQue cta.OrdQue)
	OnOrdDtl     func(handle uint64, stdCode string, ordDtl cta.OrdDtl)
	OnTrans      func(handle uint64, stdCode string, trans cta.Trans)

	// Extended Parser & Executer callbacks (WtPorter)
	OnParserEvent func(evtID uint32, id string)
	OnParserSub   func(id, fullCode string, isForSub bool)
	OnExecInit    func(id string)
	OnExecCmd     func(id, stdCode string, targetPos float64)

	// External Data Loader callbacks (WtBtPorter)
	OnLoadFinalBars  func(stdCode, period string) ([]cta.Bar, bool)
	OnLoadRawBars    func(stdCode, period string) ([]cta.Bar, bool)
	OnLoadAdjFactors func(stdCode string) ([]uint32, []float64, bool)
	OnLoadRawTicks   func(stdCode string, uDate uint32) ([]cta.Tick, bool)
}

// BacktestBackend abstracts WtBtPorter (real CGO bridge or deterministic fake backend).
type BacktestBackend interface {
	Load(libraryPath string) error
	Close() error
	Version() string
	GetRawStdCode(stdCode string) string

	RegisterCallbacks(cb Callbacks) error
	InitBacktest(logProfile string, isFile bool, outDir string) error
	ConfigBacktest(cfgFile string, isFile bool) error
	SetTimeRange(stime, etime uint64) error
	EnableTick(enabled bool) error
	InitCTAMocker(name string, slippage int32, hook, persistData, incremental, ratioSlp bool) (uint64, error)
	RunBacktest(needDump, async bool) error
	ReleaseBacktest() error

	// GetBars synchronously fetches and deep-copies all returned bar blocks.
	// Collection ends when this call returns (never blocks waiting for isLast).
	GetBars(handle uint64, stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, error)
	GetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error)
	GetPosition(handle uint64, stdCode string, onlyValid bool, openTag string) float64
	GetAllPositions(handle uint64) map[string]float64
	GetPositionAvgPx(handle uint64, stdCode string) float64
	GetPositionProfit(handle uint64, stdCode string) float64
	GetDetailEnterTime(handle uint64, stdCode, openTag string) uint64
	GetDetailCost(handle uint64, stdCode, openTag string) float64
	GetDetailProfit(handle uint64, stdCode, openTag string, flag int) float64
	GetFirstEnterTime(handle uint64, stdCode string) uint64
	GetLastEnterTime(handle uint64, stdCode string) uint64
	GetLastExitTime(handle uint64, stdCode string) uint64
	GetLastEnterPrice(handle uint64, stdCode string) float64
	GetLastEnterTag(handle uint64, stdCode string) string
	GetFundData(handle uint64, flag int) float64
	GetPrice(stdCode string) float64
	GetDayPrice(stdCode string, flag int) float64
	GetDate() uint32
	GetTime() uint32
	GetTradingDate() uint32

	SetPosition(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	EnterLong(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	ExitLong(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	EnterShort(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	ExitShort(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	SubBarEvents(handle uint64, stdCode, period string) error
	SubTicks(handle uint64, stdCode string) error
	LogText(handle uint64, level cta.LogLevel, message string)
	LoadUserData(handle uint64, key, defVal string) string
	SaveUserData(handle uint64, key, val string)

	SetChartKline(handle uint64, stdCode, period string)
	AddChartMark(handle uint64, price float64, icon, tag string)
	RegisterIndex(handle uint64, idxName string, indexType uint32)
	RegisterIndexLine(handle uint64, idxName, lineName string, lineType uint32) bool
	AddIndexBaseline(handle uint64, idxName, lineName string, val float64) bool
	SetIndexValue(handle uint64, idxName, lineName string, val float64) bool
}

// ExtDataBackend is optionally implemented by backends supporting WtBtPorter external data loader callbacks.
type ExtDataBackend interface {
	RegisterExtDataLoader(autoTrans bool) error
}

// HFTBacktestBackend is implemented by WtBtPorter native bridge for HFT tick/L2 backtests.
type HFTBacktestBackend interface {
	Load(libraryPath string) error
	Close() error
	Version() string
	RegisterHFTCallbacks(cb Callbacks) error
	InitBacktest(logProfile string, isFile bool, outDir string) error
	ConfigBacktest(cfgFile string, isFile bool) error
	SetTimeRange(stime, etime uint64) error
	EnableTick(enabled bool) error
	InitHFTMocker(name string, hook bool) (uint64, error)
	RunBacktest(needDump, async bool) error
	ReleaseBacktest() error

	HFTGetPosition(handle uint64, stdCode string, onlyValid bool) float64
	HFTGetPositionProfit(handle uint64, stdCode string) float64
	HFTGetPositionAvgPx(handle uint64, stdCode string) float64
	HFTGetUndone(handle uint64, stdCode string) float64
	HFTGetPrice(stdCode string) float64
	HFTGetDate() uint32
	HFTGetTime() uint32
	HFTGetSecs() uint32
	HFTGetBars(handle uint64, stdCode, period string, barCnt uint32) ([]cta.Bar, error)
	HFTGetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error)
	HFTGetOrdQue(handle uint64, stdCode string, count uint32) ([]cta.OrdQue, error)
	HFTGetOrdDtl(handle uint64, stdCode string, count uint32) ([]cta.OrdDtl, error)
	HFTGetTrans(handle uint64, stdCode string, count uint32) ([]cta.Trans, error)
	HFTSubTicks(handle uint64, stdCode string) error
	HFTSubOrdQue(handle uint64, stdCode string) error
	HFTSubOrdDtl(handle uint64, stdCode string) error
	HFTSubTrans(handle uint64, stdCode string) error
	HFTBuy(handle uint64, stdCode string, price, qty float64, userTag string, flag int) ([]uint32, error)
	HFTSell(handle uint64, stdCode string, price, qty float64, userTag string, flag int) ([]uint32, error)
	HFTCancel(handle uint64, localID uint32) bool
	HFTCancelAll(handle uint64, stdCode string, isBuy bool) ([]uint32, error)
	HFTLogText(handle uint64, level cta.LogLevel, message string)
	HFTLoadUserData(handle uint64, key, defVal string) string
	HFTSaveUserData(handle uint64, key, val string)
}

// SELBacktestBackend is implemented by WtBtPorter native bridge for SEL scheduled cross-sectional backtests.
type SELBacktestBackend interface {
	Load(libraryPath string) error
	Close() error
	Version() string
	RegisterSELCallbacks(cb Callbacks) error
	InitBacktest(logProfile string, isFile bool, outDir string) error
	ConfigBacktest(cfgFile string, isFile bool) error
	SetTimeRange(stime, etime uint64) error
	EnableTick(enabled bool) error
	InitSELMocker(name string, date, time uint32, period, trdtpl, session string, slippage int32, ratioSlp bool) (uint64, error)
	RunBacktest(needDump, async bool) error
	ReleaseBacktest() error

	SELGetPosition(handle uint64, stdCode string, onlyValid bool, openTag string) float64
	SELSetPosition(handle uint64, stdCode string, qty float64, userTag string) error
	SELGetAllPositions(handle uint64) map[string]float64
	SELGetPrice(stdCode string) float64
	SELGetDayPrice(stdCode string, flag int) float64
	SELGetFundData(handle uint64, flag int) float64
	SELGetDate() uint32
	SELGetTime() uint32
	SELGetTradingDate() uint32
	SELGetBars(handle uint64, stdCode, period string, barCnt uint32) ([]cta.Bar, error)
	SELGetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error)
	SELSubTicks(handle uint64, stdCode string) error
	SELLogText(handle uint64, level cta.LogLevel, message string)
	SELLoadUserData(handle uint64, key, defVal string) string
	SELSaveUserData(handle uint64, key, val string)
}
