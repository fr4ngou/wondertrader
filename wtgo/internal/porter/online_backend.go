package porter

import "wondertrader/wtgo/pkg/cta"

// OnlineBackend abstracts WtPorter (online CTA / SEL / HFT + ExtParser + ExtExecuter).
type OnlineBackend interface {
	Load(libraryPath string) error
	Close() error
	Version() string
	GetRawStdCode(stdCode string) string

	RegisterCTACallbacks(cb Callbacks) error
	RegisterSELCallbacks(cb Callbacks) error
	RegisterHFTCallbacks(cb Callbacks) error
	RegisterParserCallbacks(cb Callbacks) error
	RegisterExecCallbacks(cb Callbacks) error

	InitPorter(logCfg string, isFile bool, genDir string) error
	ConfigPorter(cfgFile string, isFile bool) error
	RunPorter(async bool) error
	ReleasePorter() error

	CreateExtParser(id string) bool
	CreateExtExecuter(id string) bool
	ParserPushQuote(id string, tick cta.Tick, procFlag uint32) error

	CreateCTAContext(name string, slippage int32) (uint64, error)
	CreateSELContext(name string, date, time uint32, period, trdtpl, session string, slippage int32) (uint64, error)
	CreateHFTContext(name, trader string, agent bool, slippage int32) (uint64, error)

	// Online CTA
	CTAGetBars(handle uint64, stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, error)
	CTAGetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error)
	CTAGetPosition(handle uint64, stdCode string, onlyValid bool, openTag string) float64
	CTAGetAllPositions(handle uint64) map[string]float64
	CTAGetPositionAvgPx(handle uint64, stdCode string) float64
	CTAGetPositionProfit(handle uint64, stdCode string) float64
	CTAGetDetailEnterTime(handle uint64, stdCode, openTag string) uint64
	CTAGetDetailCost(handle uint64, stdCode, openTag string) float64
	CTAGetDetailProfit(handle uint64, stdCode, openTag string, flag int) float64
	CTAGetFirstEnterTime(handle uint64, stdCode string) uint64
	CTAGetLastEnterTime(handle uint64, stdCode string) uint64
	CTAGetLastExitTime(handle uint64, stdCode string) uint64
	CTAGetLastEnterPrice(handle uint64, stdCode string) float64
	CTAGetLastEnterTag(handle uint64, stdCode string) string
	CTAGetFundData(handle uint64, flag int) float64
	CTAGetPrice(stdCode string) float64
	CTAGetDayPrice(stdCode string, flag int) float64
	CTAGetDate() uint32
	CTAGetTime() uint32
	CTAGetTradingDate() uint32
	CTASetPosition(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	CTAEnterLong(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	CTAExitLong(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	CTAEnterShort(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	CTAExitShort(handle uint64, stdCode string, qty float64, userTag string, limitPrice, stopPrice float64) error
	CTASubBarEvents(handle uint64, stdCode, period string) error
	CTASubTicks(handle uint64, stdCode string) error
	CTALogText(handle uint64, level cta.LogLevel, message string)
	CTALoadUserData(handle uint64, key, defVal string) string
	CTASaveUserData(handle uint64, key, val string)
	CTASetChartKline(handle uint64, stdCode, period string)
	CTAAddChartMark(handle uint64, price float64, icon, tag string)
	CTARegisterIndex(handle uint64, idxName string, indexType uint32)
	CTARegisterIndexLine(handle uint64, idxName, lineName string, lineType uint32) bool
	CTAAddIndexBaseline(handle uint64, idxName, lineName string, val float64) bool
	CTASetIndexValue(handle uint64, idxName, lineName string, val float64) bool

	// Online HFT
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

	// Online SEL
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
