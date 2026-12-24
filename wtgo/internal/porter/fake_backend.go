package porter

import (
	"errors"
	"sync"

	"wondertrader/wtgo/pkg/cta"
)

// SetPosCall captures a single call made to native cta_set_position or enter/exit methods.
type SetPosCall struct {
	Op         string // "set_position", "enter_long", "exit_long", "enter_short", "exit_short"
	Handle     uint64
	StdCode    string
	Qty        float64
	UserTag    string
	LimitPrice float64
	StopPrice  float64
	CurDate    uint32
	CurTime    uint32
}

// FakeEvent models a scripted event executed during FakeBackend.RunBacktest.
type FakeEvent struct {
	Kind        string // "session_begin", "bar", "tick", "cond", "calc", "session_end"
	TradingDate uint32
	CurDate     uint32
	CurTime     uint32
	StdCode     string
	Period      string
	Bar         cta.Bar
	Tick        cta.Tick
	Target      float64
	Price       float64
	UserTag     string
}

// FakeBackend is an in-memory deterministic BacktestBackend used for host unit tests.
type FakeBackend struct {
	mu sync.Mutex

	Loaded         bool
	Released       bool
	ExtDataEnabled bool
	VersionStr     string
	CallOrder      []string
	SetPosCalls    []SetPosCall
	SubBars        []string
	SubTickList    []string
	Logs           []string
	ChartMarks     []string
	IndexValues    map[string]float64
	UserData       map[string]string
	Positions      map[string]float64
	Prices         map[string]float64
	Bars           map[string][]cta.Bar
	Ticks          map[string][]cta.Tick
	Events         []FakeEvent

	HandleID          uint64
	CurDate           uint32
	CurTime           uint32
	CurTDate          uint32
	FundEquity        float64
	SplitIntoBlocks   int
	AppendNullBlock   bool
	OmitIsLast        bool
	PoisonAfterReturn bool
	OnGetBarsHook     func(stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, bool)
	InitErr           error
	// WriteErrAt (1-based) injects WriteErr on the Nth backend write call for short-circuit tests.
	WriteErrAt int
	WriteErr   error

	cb Callbacks
}

func NewFakeBackend() *FakeBackend {
	return &FakeBackend{
		VersionStr:  "FAKE 1.0",
		IndexValues: make(map[string]float64),
		UserData:    make(map[string]string),
		Positions:   make(map[string]float64),
		Prices:      make(map[string]float64),
		Bars:        make(map[string][]cta.Bar),
		Ticks:       make(map[string][]cta.Tick),
		HandleID:    1,
		FundEquity:  1000000.0,
	}
}

func (f *FakeBackend) record(step string) {
	f.mu.Lock()
	f.CallOrder = append(f.CallOrder, step)
	f.mu.Unlock()
}

func (f *FakeBackend) Load(libraryPath string) error {
	f.record("Load")
	if f.InitErr != nil {
		return f.InitErr
	}
	f.Loaded = true
	return nil
}

func (f *FakeBackend) Close() error {
	f.record("Close")
	f.Loaded = false
	return nil
}

func (f *FakeBackend) Version() string                   { return f.VersionStr }
func (f *FakeBackend) GetRawStdCode(stdCode string) string { return stdCode }

func (f *FakeBackend) RegisterCallbacks(cb Callbacks) error {
	f.record("RegisterCallbacks")
	f.cb = cb
	return nil
}

func (f *FakeBackend) RegisterExtDataLoader(autoTrans bool) error {
	f.record("RegisterExtDataLoader")
	f.ExtDataEnabled = true
	return nil
}

func (f *FakeBackend) InitBacktest(logProfile string, isFile bool, outDir string) error {
	f.record("InitBacktest")
	return nil
}

func (f *FakeBackend) ConfigBacktest(cfgFile string, isFile bool) error {
	f.record("ConfigBacktest")
	return nil
}

func (f *FakeBackend) SetTimeRange(stime, etime uint64) error {
	f.record("SetTimeRange")
	return nil
}

func (f *FakeBackend) EnableTick(enabled bool) error {
	f.record("EnableTick")
	return nil
}

func (f *FakeBackend) InitCTAMocker(name string, slippage int32, hook, persistData, incremental, ratioSlp bool) (uint64, error) {
	f.record("InitCTAMocker")
	return f.HandleID, nil
}

func (f *FakeBackend) RunBacktest(needDump, async bool) error {
	if async {
		return errors.New("async unsupported in FakeBackend")
	}
	f.record("RunBacktest")
	if f.cb.OnInit != nil {
		f.cb.OnInit(f.HandleID)
	}
	for _, ev := range f.Events {
		switch ev.Kind {
		case "session_begin":
			f.CurTDate = ev.TradingDate
			if f.cb.OnSessionEvent != nil {
				f.cb.OnSessionEvent(f.HandleID, ev.TradingDate, true)
			}
		case "bar":
			if f.cb.OnBar != nil {
				f.cb.OnBar(f.HandleID, ev.StdCode, ev.Period, ev.Bar)
			}
		case "tick":
			if f.cb.OnTick != nil {
				f.cb.OnTick(f.HandleID, ev.StdCode, ev.Tick)
			}
		case "cond":
			if f.cb.OnCondTriggered != nil {
				f.cb.OnCondTriggered(f.HandleID, ev.StdCode, ev.Target, ev.Price, ev.UserTag)
			}
		case "calc":
			f.CurDate = ev.CurDate
			f.CurTime = ev.CurTime
			if f.cb.OnCalculate != nil {
				f.cb.OnCalculate(f.HandleID, ev.CurDate, ev.CurTime)
			}
		case "session_end":
			if f.cb.OnSessionEvent != nil {
				f.cb.OnSessionEvent(f.HandleID, ev.TradingDate, false)
			}
		}
	}
	if f.cb.OnEvent != nil {
		f.cb.OnEvent(EventBacktestEnd, f.CurDate, f.CurTime)
	}
	return nil
}

func (f *FakeBackend) ReleaseBacktest() error {
	f.record("ReleaseBacktest")
	f.Released = true
	return nil
}

func poisonBar(b *cta.Bar) {
	b.Date = 0xFFFFFFFF
	b.RawTime = 0xFFFFFFFFFFFFFFFF
	b.CloseTime = 0xFFFFFFFFFFFFFFFF
	b.Open = -999999
	b.High = -999999
	b.Low = -999999
	b.Close = -999999
	b.Settle = -999999
	b.Money = -999999
	b.Volume = -999999
	b.Hold = -999999
	b.Add = -999999
}

func (f *FakeBackend) GetBars(handle uint64, stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, error) {
	var raw []cta.Bar
	if f.OnGetBarsHook != nil {
		if hooked, ok := f.OnGetBarsHook(stdCode, period, barCnt, isMain); ok {
			raw = hooked
		}
	}
	if raw == nil {
		key := stdCode + "#" + period
		src := f.Bars[key]
		if len(src) == 0 {
			return nil, nil
		}
		start := 0
		if barCnt > 0 && uint32(len(src)) > barCnt {
			start = len(src) - int(barCnt)
		}
		raw = src[start:]
	}
	if len(raw) == 0 {
		return nil, nil
	}

	blocks := f.SplitIntoBlocks
	if blocks <= 1 {
		blocks = 1
	}
	out := make([]cta.Bar, 0, len(raw))
	chunk := (len(raw) + blocks - 1) / blocks
	for i := 0; i < len(raw); i += chunk {
		end := i + chunk
		if end > len(raw) {
			end = len(raw)
		}
		buf := make([]cta.Bar, end-i)
		copy(buf, raw[i:end])
		out = append(out, buf...)
		if f.PoisonAfterReturn {
			for j := range buf {
				poisonBar(&buf[j])
			}
		}
	}
	_ = f.AppendNullBlock
	_ = f.OmitIsLast
	return out, nil
}

func (f *FakeBackend) GetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error) {
	src := f.Ticks[stdCode]
	if len(src) == 0 {
		return nil, nil
	}
	start := 0
	if tickCnt > 0 && uint32(len(src)) > tickCnt {
		start = len(src) - int(tickCnt)
	}
	out := make([]cta.Tick, len(src)-start)
	copy(out, src[start:])
	return out, nil
}

func (f *FakeBackend) GetPosition(handle uint64, stdCode string, onlyValid bool, openTag string) float64 {
	return f.Positions[stdCode]
}
func (f *FakeBackend) GetAllPositions(handle uint64) map[string]float64 {
	out := make(map[string]float64, len(f.Positions))
	for k, v := range f.Positions {
		out[k] = v
	}
	return out
}
func (f *FakeBackend) GetPositionAvgPx(handle uint64, stdCode string) float64 { return f.Prices[stdCode] }
func (f *FakeBackend) GetPositionProfit(handle uint64, stdCode string) float64 { return 0 }
func (f *FakeBackend) GetDetailEnterTime(handle uint64, stdCode, openTag string) uint64 {
	return 0
}
func (f *FakeBackend) GetDetailCost(handle uint64, stdCode, openTag string) float64 { return 0 }
func (f *FakeBackend) GetDetailProfit(handle uint64, stdCode, openTag string, flag int) float64 {
	return 0
}
func (f *FakeBackend) GetFirstEnterTime(handle uint64, stdCode string) uint64  { return 0 }
func (f *FakeBackend) GetLastEnterTime(handle uint64, stdCode string) uint64   { return 0 }
func (f *FakeBackend) GetLastExitTime(handle uint64, stdCode string) uint64    { return 0 }
func (f *FakeBackend) GetLastEnterPrice(handle uint64, stdCode string) float64 { return f.Prices[stdCode] }
func (f *FakeBackend) GetLastEnterTag(handle uint64, stdCode string) string    { return "" }
func (f *FakeBackend) GetFundData(handle uint64, flag int) float64             { return f.FundEquity }
func (f *FakeBackend) GetPrice(stdCode string) float64                         { return f.Prices[stdCode] }
func (f *FakeBackend) GetDayPrice(stdCode string, flag int) float64            { return f.Prices[stdCode] }
func (f *FakeBackend) GetDate() uint32                                         { return f.CurDate }
func (f *FakeBackend) GetTime() uint32                                         { return f.CurTime }
func (f *FakeBackend) GetTradingDate() uint32                                  { return f.CurTDate }

func (f *FakeBackend) recordWrite(op string, handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	f.SetPosCalls = append(f.SetPosCalls, SetPosCall{
		Op:         op,
		Handle:     handle,
		StdCode:    stdCode,
		Qty:        qty,
		UserTag:    userTag,
		LimitPrice: lp,
		StopPrice:  sp,
		CurDate:    f.CurDate,
		CurTime:    f.CurTime,
	})
	if f.WriteErr != nil && f.WriteErrAt > 0 && len(f.SetPosCalls) == f.WriteErrAt {
		return f.WriteErr
	}
	return nil
}

func (f *FakeBackend) SetPosition(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	if err := f.recordWrite("set_position", handle, stdCode, qty, userTag, lp, sp); err != nil {
		return err
	}
	f.Positions[stdCode] = qty
	return nil
}
func (f *FakeBackend) EnterLong(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	if err := f.recordWrite("enter_long", handle, stdCode, qty, userTag, lp, sp); err != nil {
		return err
	}
	f.Positions[stdCode] += qty
	return nil
}
func (f *FakeBackend) ExitLong(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	if err := f.recordWrite("exit_long", handle, stdCode, qty, userTag, lp, sp); err != nil {
		return err
	}
	f.Positions[stdCode] -= qty
	return nil
}
func (f *FakeBackend) EnterShort(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	if err := f.recordWrite("enter_short", handle, stdCode, qty, userTag, lp, sp); err != nil {
		return err
	}
	f.Positions[stdCode] -= qty
	return nil
}
func (f *FakeBackend) ExitShort(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	if err := f.recordWrite("exit_short", handle, stdCode, qty, userTag, lp, sp); err != nil {
		return err
	}
	f.Positions[stdCode] += qty
	return nil
}

func (f *FakeBackend) SubBarEvents(handle uint64, stdCode, period string) error {
	f.SubBars = append(f.SubBars, stdCode+"#"+period)
	return nil
}
func (f *FakeBackend) SubTicks(handle uint64, stdCode string) error {
	f.SubTickList = append(f.SubTickList, stdCode)
	return nil
}
func (f *FakeBackend) LogText(handle uint64, level cta.LogLevel, message string) {
	f.Logs = append(f.Logs, message)
}
func (f *FakeBackend) LoadUserData(handle uint64, key, defVal string) string {
	if v, ok := f.UserData[key]; ok {
		return v
	}
	return defVal
}
func (f *FakeBackend) SaveUserData(handle uint64, key, val string) {
	f.UserData[key] = val
}
func (f *FakeBackend) SetChartKline(handle uint64, stdCode, period string) {}
func (f *FakeBackend) AddChartMark(handle uint64, price float64, icon, tag string) {
	f.ChartMarks = append(f.ChartMarks, tag)
}
func (f *FakeBackend) RegisterIndex(handle uint64, idxName string, indexType uint32) {}
func (f *FakeBackend) RegisterIndexLine(handle uint64, idxName, lineName string, lineType uint32) bool {
	return true
}
func (f *FakeBackend) AddIndexBaseline(handle uint64, idxName, lineName string, val float64) bool {
	return true
}
func (f *FakeBackend) SetIndexValue(handle uint64, idxName, lineName string, val float64) bool {
	f.IndexValues[idxName+"."+lineName] = val
	return true
}

// FakeOnlineBackend is a lightweight in-memory OnlineBackend for unit testing online host guards.
type FakeOnlineBackend struct {
	FakeBackend
	ExtParsers   []string
	ExtExecuters []string
	PushedTicks  []cta.Tick
	ExecCmds     []string
}

func NewFakeOnlineBackend() *FakeOnlineBackend {
	return &FakeOnlineBackend{FakeBackend: *NewFakeBackend()}
}

func (o *FakeOnlineBackend) RegisterCTACallbacks(cb Callbacks) error {
	return o.RegisterCallbacks(cb)
}
func (o *FakeOnlineBackend) RegisterSELCallbacks(cb Callbacks) error {
	return o.RegisterCallbacks(cb)
}
func (o *FakeOnlineBackend) RegisterHFTCallbacks(cb Callbacks) error {
	return o.RegisterCallbacks(cb)
}
func (o *FakeOnlineBackend) RegisterParserCallbacks(cb Callbacks) error {
	o.cb.OnParserEvent = cb.OnParserEvent
	o.cb.OnParserSub = cb.OnParserSub
	return nil
}
func (o *FakeOnlineBackend) RegisterExecCallbacks(cb Callbacks) error {
	o.cb.OnExecInit = cb.OnExecInit
	o.cb.OnExecCmd = cb.OnExecCmd
	return nil
}
func (o *FakeOnlineBackend) InitPorter(logCfg string, isFile bool, genDir string) error {
	o.record("InitPorter")
	return nil
}
func (o *FakeOnlineBackend) ConfigPorter(cfgFile string, isFile bool) error {
	o.record("ConfigPorter")
	return nil
}
func (o *FakeOnlineBackend) RunPorter(async bool) error {
	return o.RunBacktest(false, false)
}
func (o *FakeOnlineBackend) ReleasePorter() error {
	return o.ReleaseBacktest()
}
func (o *FakeOnlineBackend) CreateExtParser(id string) bool {
	o.ExtParsers = append(o.ExtParsers, id)
	return true
}
func (o *FakeOnlineBackend) CreateExtExecuter(id string) bool {
	o.ExtExecuters = append(o.ExtExecuters, id)
	return true
}
func (o *FakeOnlineBackend) ParserPushQuote(id string, tick cta.Tick, procFlag uint32) error {
	o.PushedTicks = append(o.PushedTicks, tick)
	return nil
}
func (o *FakeOnlineBackend) CreateCTAContext(name string, slippage int32) (uint64, error) {
	return o.HandleID, nil
}
func (o *FakeOnlineBackend) CreateSELContext(name string, date, time uint32, period, trdtpl, session string, slippage int32) (uint64, error) {
	return o.HandleID, nil
}
func (o *FakeOnlineBackend) CreateHFTContext(name, trader string, agent bool, slippage int32) (uint64, error) {
	return o.HandleID, nil
}

// CTA delegations
func (o *FakeOnlineBackend) CTAGetBars(h uint64, code, period string, cnt uint32, isMain bool) ([]cta.Bar, error) {
	return o.GetBars(h, code, period, cnt, isMain)
}
func (o *FakeOnlineBackend) CTAGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	return o.GetTicks(h, code, cnt)
}
func (o *FakeOnlineBackend) CTAGetPosition(h uint64, code string, onlyValid bool, tag string) float64 {
	return o.GetPosition(h, code, onlyValid, tag)
}
func (o *FakeOnlineBackend) CTAGetAllPositions(h uint64) map[string]float64 {
	return o.GetAllPositions(h)
}
func (o *FakeOnlineBackend) CTAGetPositionAvgPx(h uint64, code string) float64 {
	return o.GetPositionAvgPx(h, code)
}
func (o *FakeOnlineBackend) CTAGetPositionProfit(h uint64, code string) float64 {
	return o.GetPositionProfit(h, code)
}
func (o *FakeOnlineBackend) CTAGetDetailEnterTime(h uint64, code, tag string) uint64 {
	return o.GetDetailEnterTime(h, code, tag)
}
func (o *FakeOnlineBackend) CTAGetDetailCost(h uint64, code, tag string) float64 {
	return o.GetDetailCost(h, code, tag)
}
func (o *FakeOnlineBackend) CTAGetDetailProfit(h uint64, code, tag string, flag int) float64 {
	return o.GetDetailProfit(h, code, tag, flag)
}
func (o *FakeOnlineBackend) CTAGetFirstEnterTime(h uint64, code string) uint64 {
	return o.GetFirstEnterTime(h, code)
}
func (o *FakeOnlineBackend) CTAGetLastEnterTime(h uint64, code string) uint64 {
	return o.GetLastEnterTime(h, code)
}
func (o *FakeOnlineBackend) CTAGetLastExitTime(h uint64, code string) uint64 {
	return o.GetLastExitTime(h, code)
}
func (o *FakeOnlineBackend) CTAGetLastEnterPrice(h uint64, code string) float64 {
	return o.GetLastEnterPrice(h, code)
}
func (o *FakeOnlineBackend) CTAGetLastEnterTag(h uint64, code string) string {
	return o.GetLastEnterTag(h, code)
}
func (o *FakeOnlineBackend) CTAGetFundData(h uint64, flag int) float64 { return o.GetFundData(h, flag) }
func (o *FakeOnlineBackend) CTAGetPrice(code string) float64           { return o.GetPrice(code) }
func (o *FakeOnlineBackend) CTAGetDayPrice(code string, flag int) float64 {
	return o.GetDayPrice(code, flag)
}
func (o *FakeOnlineBackend) CTAGetDate() uint32        { return o.GetDate() }
func (o *FakeOnlineBackend) CTAGetTime() uint32        { return o.GetTime() }
func (o *FakeOnlineBackend) CTAGetTradingDate() uint32 { return o.GetTradingDate() }
func (o *FakeOnlineBackend) CTASetPosition(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	return o.SetPosition(h, code, qty, tag, lp, sp)
}
func (o *FakeOnlineBackend) CTAEnterLong(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	return o.EnterLong(h, code, qty, tag, lp, sp)
}
func (o *FakeOnlineBackend) CTAExitLong(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	return o.ExitLong(h, code, qty, tag, lp, sp)
}
func (o *FakeOnlineBackend) CTAEnterShort(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	return o.EnterShort(h, code, qty, tag, lp, sp)
}
func (o *FakeOnlineBackend) CTAExitShort(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	return o.ExitShort(h, code, qty, tag, lp, sp)
}
func (o *FakeOnlineBackend) CTASubBarEvents(h uint64, code, period string) error {
	return o.SubBarEvents(h, code, period)
}
func (o *FakeOnlineBackend) CTASubTicks(h uint64, code string) error { return o.SubTicks(h, code) }
func (o *FakeOnlineBackend) CTALogText(h uint64, level cta.LogLevel, msg string) {
	o.LogText(h, level, msg)
}
func (o *FakeOnlineBackend) CTALoadUserData(h uint64, key, defVal string) string {
	return o.LoadUserData(h, key, defVal)
}
func (o *FakeOnlineBackend) CTASaveUserData(h uint64, key, val string) { o.SaveUserData(h, key, val) }
func (o *FakeOnlineBackend) CTASetChartKline(h uint64, code, period string) {
	o.SetChartKline(h, code, period)
}
func (o *FakeOnlineBackend) CTAAddChartMark(h uint64, price float64, icon, tag string) {
	o.AddChartMark(h, price, icon, tag)
}
func (o *FakeOnlineBackend) CTARegisterIndex(h uint64, idxName string, indexType uint32) {
	o.RegisterIndex(h, idxName, indexType)
}
func (o *FakeOnlineBackend) CTARegisterIndexLine(h uint64, idxName, lineName string, lineType uint32) bool {
	return o.RegisterIndexLine(h, idxName, lineName, lineType)
}
func (o *FakeOnlineBackend) CTAAddIndexBaseline(h uint64, idxName, lineName string, val float64) bool {
	return o.AddIndexBaseline(h, idxName, lineName, val)
}
func (o *FakeOnlineBackend) CTASetIndexValue(h uint64, idxName, lineName string, val float64) bool {
	return o.SetIndexValue(h, idxName, lineName, val)
}

// HFT stubs for interface satisfaction
func (o *FakeOnlineBackend) HFTGetPosition(h uint64, code string, onlyValid bool) float64 {
	return o.GetPosition(h, code, onlyValid, "")
}
func (o *FakeOnlineBackend) HFTGetPositionProfit(h uint64, code string) float64 { return 0 }
func (o *FakeOnlineBackend) HFTGetPositionAvgPx(h uint64, code string) float64  { return 0 }
func (o *FakeOnlineBackend) HFTGetUndone(h uint64, code string) float64         { return 0 }
func (o *FakeOnlineBackend) HFTGetPrice(code string) float64                    { return o.GetPrice(code) }
func (o *FakeOnlineBackend) HFTGetDate() uint32                                 { return o.GetDate() }
func (o *FakeOnlineBackend) HFTGetTime() uint32                                 { return o.GetTime() }
func (o *FakeOnlineBackend) HFTGetSecs() uint32                                 { return 0 }
func (o *FakeOnlineBackend) HFTGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	return o.GetBars(h, code, period, cnt, false)
}
func (o *FakeOnlineBackend) HFTGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	return o.GetTicks(h, code, cnt)
}
func (o *FakeOnlineBackend) HFTGetOrdQue(h uint64, code string, cnt uint32) ([]cta.OrdQue, error) {
	return nil, nil
}
func (o *FakeOnlineBackend) HFTGetOrdDtl(h uint64, code string, cnt uint32) ([]cta.OrdDtl, error) {
	return nil, nil
}
func (o *FakeOnlineBackend) HFTGetTrans(h uint64, code string, cnt uint32) ([]cta.Trans, error) {
	return nil, nil
}
func (o *FakeOnlineBackend) HFTSubTicks(h uint64, code string) error  { return o.SubTicks(h, code) }
func (o *FakeOnlineBackend) HFTSubOrdQue(h uint64, code string) error { return nil }
func (o *FakeOnlineBackend) HFTSubOrdDtl(h uint64, code string) error { return nil }
func (o *FakeOnlineBackend) HFTSubTrans(h uint64, code string) error  { return nil }
func (o *FakeOnlineBackend) HFTBuy(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	return []uint32{1}, nil
}
func (o *FakeOnlineBackend) HFTSell(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	return []uint32{2}, nil
}
func (o *FakeOnlineBackend) HFTCancel(h uint64, localID uint32) bool { return true }
func (o *FakeOnlineBackend) HFTCancelAll(h uint64, code string, isBuy bool) ([]uint32, error) {
	return nil, nil
}
func (o *FakeOnlineBackend) HFTLogText(h uint64, level cta.LogLevel, msg string) {
	o.LogText(h, level, msg)
}
func (o *FakeOnlineBackend) HFTLoadUserData(h uint64, key, defVal string) string {
	return o.LoadUserData(h, key, defVal)
}
func (o *FakeOnlineBackend) HFTSaveUserData(h uint64, key, val string) { o.SaveUserData(h, key, val) }

// SEL stubs for interface satisfaction
func (o *FakeOnlineBackend) SELGetPosition(h uint64, code string, onlyValid bool, tag string) float64 {
	return o.GetPosition(h, code, onlyValid, tag)
}
func (o *FakeOnlineBackend) SELSetPosition(h uint64, code string, qty float64, tag string) error {
	return o.SetPosition(h, code, qty, tag, 0, 0)
}
func (o *FakeOnlineBackend) SELGetAllPositions(h uint64) map[string]float64 {
	return o.GetAllPositions(h)
}
func (o *FakeOnlineBackend) SELGetPrice(code string) float64             { return o.GetPrice(code) }
func (o *FakeOnlineBackend) SELGetDayPrice(code string, flag int) float64 { return o.GetDayPrice(code, flag) }
func (o *FakeOnlineBackend) SELGetFundData(h uint64, flag int) float64   { return o.GetFundData(h, flag) }
func (o *FakeOnlineBackend) SELGetDate() uint32                          { return o.GetDate() }
func (o *FakeOnlineBackend) SELGetTime() uint32                          { return o.GetTime() }
func (o *FakeOnlineBackend) SELGetTradingDate() uint32                   { return o.GetTradingDate() }
func (o *FakeOnlineBackend) SELGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	return o.GetBars(h, code, period, cnt, false)
}
func (o *FakeOnlineBackend) SELGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	return o.GetTicks(h, code, cnt)
}
func (o *FakeOnlineBackend) SELSubTicks(h uint64, code string) error { return o.SubTicks(h, code) }
func (o *FakeOnlineBackend) SELLogText(h uint64, level cta.LogLevel, msg string) {
	o.LogText(h, level, msg)
}
func (o *FakeOnlineBackend) SELLoadUserData(h uint64, key, defVal string) string {
	return o.LoadUserData(h, key, defVal)
}
func (o *FakeOnlineBackend) SELSaveUserData(h uint64, key, val string) { o.SaveUserData(h, key, val) }
