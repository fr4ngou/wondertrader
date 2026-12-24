//go:build cgo && (linux || windows)

package porter

/*
#cgo linux LDFLAGS: -ldl
#include <stdlib.h>
#include <string.h>
#include "cbridge.h"
*/
import "C"

import (
	"errors"
	"fmt"
	"strconv"
	"strings"
	"sync"
	"unsafe"

	"wondertrader/wtgo/pkg/cta"
)

type bridgeState struct {
	mu          sync.Mutex
	queryMu     sync.Mutex
	callbacks   Callbacks
	barCollect  map[uint64][]cta.Bar
	barPeriod   map[uint64]string
	tickCollect map[uint64][]cta.Tick
	queCollect  map[uint64][]cta.OrdQue
	dtlCollect  map[uint64][]cta.OrdDtl
	trnCollect  map[uint64][]cta.Trans
	posCollect  map[uint64]map[string]float64
	panicErr    error
}

var gState = &bridgeState{
	barCollect:  make(map[uint64][]cta.Bar),
	barPeriod:   make(map[uint64]string),
	tickCollect: make(map[uint64][]cta.Tick),
	queCollect:  make(map[uint64][]cta.OrdQue),
	dtlCollect:  make(map[uint64][]cta.OrdDtl),
	trnCollect:  make(map[uint64][]cta.Trans),
	posCollect:  make(map[uint64]map[string]float64),
}

// BridgeSizes reports C-side sizeof values verified by _Static_assert.
func BridgeSizes() (barSize, tickSize, transSize, ordDtlSize, ordQueSize, ctxHandlerSize int) {
	return int(C.wtbt_bar_struct_size()),
		int(C.wtbt_tick_struct_size()),
		int(C.wtbt_trans_struct_size()),
		int(C.wtbt_orddtl_struct_size()),
		int(C.wtbt_ordque_struct_size()),
		int(C.wtbt_ctx_handler_size())
}

var (
	gBtMu     sync.Mutex
	gBtLoaded bool
	gRtMu     sync.Mutex
	gRtLoaded bool
)

func openBt(libraryPath string) error {
	gBtMu.Lock()
	defer gBtMu.Unlock()
	if gBtLoaded {
		return nil
	}
	cpath := C.CString(libraryPath)
	defer C.free(unsafe.Pointer(cpath))
	errBuf := make([]byte, 512)
	rc := C.wtbt_open(cpath, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf)))
	if rc != 0 {
		msg := strings.TrimRight(string(errBuf), "\x00")
		return fmt.Errorf("failed to load %s: %s", libraryPath, msg)
	}
	gBtLoaded = true
	return nil
}

func closeBt() {
	gBtMu.Lock()
	defer gBtMu.Unlock()
	if gBtLoaded {
		C.wtbt_close()
		gBtLoaded = false
	}
}

func openRt(libraryPath string) error {
	gRtMu.Lock()
	defer gRtMu.Unlock()
	if gRtLoaded {
		return nil
	}
	cpath := C.CString(libraryPath)
	defer C.free(unsafe.Pointer(cpath))
	errBuf := make([]byte, 512)
	rc := C.wtrt_open(cpath, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf)))
	if rc != 0 {
		msg := strings.TrimRight(string(errBuf), "\x00")
		return fmt.Errorf("failed to load %s: %s", libraryPath, msg)
	}
	gRtLoaded = true
	return nil
}

func closeRt() {
	gRtMu.Lock()
	defer gRtMu.Unlock()
	if gRtLoaded {
		C.wtrt_close()
		gRtLoaded = false
	}
}

func setCallbacks(cb Callbacks) {
	gState.mu.Lock()
	prev := gState.callbacks
	if cb.OnParserEvent == nil {
		cb.OnParserEvent = prev.OnParserEvent
	}
	if cb.OnParserSub == nil {
		cb.OnParserSub = prev.OnParserSub
	}
	if cb.OnExecInit == nil {
		cb.OnExecInit = prev.OnExecInit
	}
	if cb.OnExecCmd == nil {
		cb.OnExecCmd = prev.OnExecCmd
	}
	gState.callbacks = cb
	gState.panicErr = nil
	gState.mu.Unlock()
}

func takePanicErr() error {
	gState.mu.Lock()
	perr := gState.panicErr
	gState.panicErr = nil
	gState.mu.Unlock()
	return perr
}

func parseOrderIDs(csvStr string) []uint32 {
	csvStr = strings.TrimSpace(csvStr)
	if csvStr == "" {
		return nil
	}
	parts := strings.Split(csvStr, ",")
	out := make([]uint32, 0, len(parts))
	for _, p := range parts {
		p = strings.TrimSpace(p)
		if p == "" {
			continue
		}
		if id, err := strconv.ParseUint(p, 10, 32); err == nil {
			out = append(out, uint32(id))
		}
	}
	return out
}

func cGoStr(p *C.char) string {
	if p == nil {
		return ""
	}
	return C.GoString(p)
}

func cFixedStr(ptr *C.char, maxLen int) string {
	if ptr == nil || maxLen <= 0 {
		return ""
	}
	raw := unsafe.Slice((*byte)(unsafe.Pointer(ptr)), maxLen)
	n := 0
	for n < len(raw) && raw[n] != 0 {
		n++
	}
	return string(raw[:n])
}

func writeFixedStr(dst *C.char, maxLen int, s string) {
	if maxLen <= 0 {
		return
	}
	buf := unsafe.Slice((*byte)(unsafe.Pointer(dst)), maxLen)
	for i := range buf {
		buf[i] = 0
	}
	n := len(s)
	if n >= maxLen {
		n = maxLen - 1
	}
	copy(buf[:n], s[:n])
}

func copyBar(src *C.WT_WTSBarStruct, period string) cta.Bar {
	date := uint32(src.date)
	rawTime := uint64(src.time)
	return cta.Bar{
		Date:      date,
		RawTime:   rawTime,
		CloseTime: cta.BarCloseTime(period, date, rawTime),
		Open:      float64(src.open),
		High:      float64(src.high),
		Low:       float64(src.low),
		Close:     float64(src.close),
		Settle:    float64(src.settle),
		Money:     float64(src.money),
		Volume:    float64(src.vol),
		Hold:      float64(src.hold),
		Add:       float64(src.add),
	}
}

func barToC(src cta.Bar) C.WT_WTSBarStruct {
	var dst C.WT_WTSBarStruct
	dst.date = C.uint32_t(src.Date)
	dst.time = C.uint64_t(src.RawTime)
	dst.open = C.double(src.Open)
	dst.high = C.double(src.High)
	dst.low = C.double(src.Low)
	dst.close = C.double(src.Close)
	dst.settle = C.double(src.Settle)
	dst.money = C.double(src.Money)
	dst.vol = C.double(src.Volume)
	dst.hold = C.double(src.Hold)
	dst.add = C.double(src.Add)
	return dst
}

func copyTick(src *C.WT_WTSTickStruct) cta.Tick {
	t := cta.Tick{
		Exchg:         cFixedStr(&src.exchg[0], 16),
		Code:          cFixedStr(&src.code[0], 32),
		Price:         float64(src.price),
		Open:          float64(src.open),
		High:          float64(src.high),
		Low:           float64(src.low),
		SettlePrice:   float64(src.settle_price),
		UpperLimit:    float64(src.upper_limit),
		LowerLimit:    float64(src.lower_limit),
		TotalVolume:   float64(src.total_volume),
		Volume:        float64(src.volume),
		TotalTurnover: float64(src.total_turnover),
		TurnOver:      float64(src.turn_over),
		OpenInterest:  float64(src.open_interest),
		DiffInterest:  float64(src.diff_interest),
		TradingDate:   uint32(src.trading_date),
		ActionDate:    uint32(src.action_date),
		ActionTime:    uint32(src.action_time),
		PreClose:      float64(src.pre_close),
		PreSettle:     float64(src.pre_settle),
		PreInterest:   float64(src.pre_interest),
	}
	for i := 0; i < 10; i++ {
		t.BidPrices[i] = float64(src.bid_prices[i])
		t.AskPrices[i] = float64(src.ask_prices[i])
		t.BidQty[i] = float64(src.bid_qty[i])
		t.AskQty[i] = float64(src.ask_qty[i])
	}
	return t
}

func tickToC(src cta.Tick) C.WT_WTSTickStruct {
	var dst C.WT_WTSTickStruct
	writeFixedStr(&dst.exchg[0], 16, src.Exchg)
	writeFixedStr(&dst.code[0], 32, src.Code)
	dst.price = C.double(src.Price)
	dst.open = C.double(src.Open)
	dst.high = C.double(src.High)
	dst.low = C.double(src.Low)
	dst.settle_price = C.double(src.SettlePrice)
	dst.upper_limit = C.double(src.UpperLimit)
	dst.lower_limit = C.double(src.LowerLimit)
	dst.total_volume = C.double(src.TotalVolume)
	dst.volume = C.double(src.Volume)
	dst.total_turnover = C.double(src.TotalTurnover)
	dst.turn_over = C.double(src.TurnOver)
	dst.open_interest = C.double(src.OpenInterest)
	dst.diff_interest = C.double(src.DiffInterest)
	dst.trading_date = C.uint32_t(src.TradingDate)
	dst.action_date = C.uint32_t(src.ActionDate)
	dst.action_time = C.uint32_t(src.ActionTime)
	dst.pre_close = C.double(src.PreClose)
	dst.pre_settle = C.double(src.PreSettle)
	dst.pre_interest = C.double(src.PreInterest)
	for i := 0; i < 10; i++ {
		dst.bid_prices[i] = C.double(src.BidPrices[i])
		dst.ask_prices[i] = C.double(src.AskPrices[i])
		dst.bid_qty[i] = C.double(src.BidQty[i])
		dst.ask_qty[i] = C.double(src.AskQty[i])
	}
	return dst
}

func copyOrdQue(src *C.WT_WTSOrdQueStruct) cta.OrdQue {
	q := cta.OrdQue{
		Exchg:       cFixedStr(&src.exchg[0], 16),
		Code:        cFixedStr(&src.code[0], 32),
		TradingDate: uint32(src.trading_date),
		ActionDate:  uint32(src.action_date),
		ActionTime:  uint32(src.action_time),
		Side:        uint32(src.side),
		Price:       float64(src.price),
		OrderItems:  uint32(src.order_items),
		QSize:       uint32(src.qsize),
	}
	for i := 0; i < 50; i++ {
		q.Volumes[i] = uint32(src.volumes[i])
	}
	return q
}

func copyOrdDtl(src *C.WT_WTSOrdDtlStruct) cta.OrdDtl {
	return cta.OrdDtl{
		Exchg:       cFixedStr(&src.exchg[0], 16),
		Code:        cFixedStr(&src.code[0], 32),
		TradingDate: uint32(src.trading_date),
		ActionDate:  uint32(src.action_date),
		ActionTime:  uint32(src.action_time),
		Index:       uint64(src.index),
		Price:       float64(src.price),
		Volume:      uint32(src.volume),
		Side:        uint32(src.side),
		OType:       uint32(src.otype),
	}
}

func copyTrans(src *C.WT_WTSTransStruct) cta.Trans {
	return cta.Trans{
		Exchg:       cFixedStr(&src.exchg[0], 16),
		Code:        cFixedStr(&src.code[0], 32),
		TradingDate: uint32(src.trading_date),
		ActionDate:  uint32(src.action_date),
		ActionTime:  uint32(src.action_time),
		Index:       int64(src.index),
		TType:       uint32(src.ttype),
		Side:        uint32(src.side),
		Price:       float64(src.price),
		Volume:      uint32(src.volume),
		AskOrder:    int64(src.askorder),
		BidOrder:    int64(src.bidorder),
	}
}

func beginBars(handle uint64, period string) {
	gState.mu.Lock()
	gState.barCollect[handle] = nil
	gState.barPeriod[handle] = period
	gState.mu.Unlock()
}

func endBars(handle uint64) []cta.Bar {
	gState.mu.Lock()
	out := gState.barCollect[handle]
	delete(gState.barCollect, handle)
	delete(gState.barPeriod, handle)
	gState.mu.Unlock()
	return out
}

func beginTicks(handle uint64) {
	gState.mu.Lock()
	gState.tickCollect[handle] = nil
	gState.mu.Unlock()
}

func endTicks(handle uint64) []cta.Tick {
	gState.mu.Lock()
	out := gState.tickCollect[handle]
	delete(gState.tickCollect, handle)
	gState.mu.Unlock()
	return out
}

func beginOrdQue(handle uint64) {
	gState.mu.Lock()
	gState.queCollect[handle] = nil
	gState.mu.Unlock()
}

func endOrdQue(handle uint64) []cta.OrdQue {
	gState.mu.Lock()
	out := gState.queCollect[handle]
	delete(gState.queCollect, handle)
	gState.mu.Unlock()
	return out
}

func beginOrdDtl(handle uint64) {
	gState.mu.Lock()
	gState.dtlCollect[handle] = nil
	gState.mu.Unlock()
}

func endOrdDtl(handle uint64) []cta.OrdDtl {
	gState.mu.Lock()
	out := gState.dtlCollect[handle]
	delete(gState.dtlCollect, handle)
	gState.mu.Unlock()
	return out
}

func beginTrans(handle uint64) {
	gState.mu.Lock()
	gState.trnCollect[handle] = nil
	gState.mu.Unlock()
}

func endTrans(handle uint64) []cta.Trans {
	gState.mu.Lock()
	out := gState.trnCollect[handle]
	delete(gState.trnCollect, handle)
	gState.mu.Unlock()
	return out
}

func beginPos(handle uint64) {
	gState.mu.Lock()
	gState.posCollect[handle] = make(map[string]float64)
	gState.mu.Unlock()
}

func endPos(handle uint64) map[string]float64 {
	gState.mu.Lock()
	out := gState.posCollect[handle]
	delete(gState.posCollect, handle)
	gState.mu.Unlock()
	return out
}

/* ==================== NativeBackend (WtBtPorter CTA) ==================== */

type NativeBackend struct{}

func NewNativeBackend() (BacktestBackend, error) { return &NativeBackend{}, nil }

func (b *NativeBackend) Load(libraryPath string) error { return openBt(libraryPath) }
func (b *NativeBackend) Close() error                  { closeBt(); return nil }
func (b *NativeBackend) Version() string               { return cGoStr(C.wtbt_get_version()) }
func (b *NativeBackend) GetRawStdCode(stdCode string) string {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return cGoStr(C.wtbt_get_raw_stdcode(cc))
}
func (b *NativeBackend) RegisterCallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtbt_register_callbacks()
	return nil
}
func (b *NativeBackend) RegisterExtDataLoader(autoTrans bool) error {
	C.wtbt_register_ext_data_loader(C.bool(autoTrans))
	return nil
}
func (b *NativeBackend) InitBacktest(logProfile string, isFile bool, outDir string) error {
	cl, co := C.CString(logProfile), C.CString(outDir)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(co))
	C.wtbt_init_backtest(cl, C.bool(isFile), co)
	return nil
}
func (b *NativeBackend) ConfigBacktest(cfgFile string, isFile bool) error {
	cc := C.CString(cfgFile)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_config_backtest(cc, C.bool(isFile))
	return nil
}
func (b *NativeBackend) SetTimeRange(stime, etime uint64) error {
	C.wtbt_set_time_range(C.uint64_t(stime), C.uint64_t(etime))
	return nil
}
func (b *NativeBackend) EnableTick(enabled bool) error {
	C.wtbt_enable_tick(C.bool(enabled))
	return nil
}
func (b *NativeBackend) InitCTAMocker(name string, slippage int32, hook, persistData, incremental, ratioSlp bool) (uint64, error) {
	cn := C.CString(name)
	defer C.free(unsafe.Pointer(cn))
	h := uint64(C.wtbt_init_cta_mocker(cn, C.int(slippage), C.bool(hook), C.bool(persistData), C.bool(incremental), C.bool(ratioSlp)))
	if h == 0 {
		return 0, errors.New("init_cta_mocker returned handle 0")
	}
	return h, nil
}
func (b *NativeBackend) RunBacktest(needDump, async bool) error {
	if async {
		return errors.New("async backtest is not supported")
	}
	C.wtbt_run_backtest(C.bool(needDump), C.bool(false))
	return takePanicErr()
}
func (b *NativeBackend) ReleaseBacktest() error {
	C.wtbt_release_backtest()
	return nil
}
func (b *NativeBackend) GetBars(handle uint64, stdCode, period string, barCnt uint32, isMain bool) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(handle, period)
	cc, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtbt_cta_get_bars(C.uint64_t(handle), cc, cp, C.uint32_t(barCnt), C.bool(isMain))
	return endBars(handle), nil
}
func (b *NativeBackend) GetTicks(handle uint64, stdCode string, tickCnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(handle)
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_cta_get_ticks(C.uint64_t(handle), cc, C.uint32_t(tickCnt))
	return endTicks(handle), nil
}
func (b *NativeBackend) GetPosition(handle uint64, stdCode string, onlyValid bool, openTag string) float64 {
	cc, ct := C.CString(stdCode), C.CString(openTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtbt_cta_get_position(C.uint64_t(handle), cc, C.bool(onlyValid), ct))
}
func (b *NativeBackend) GetAllPositions(handle uint64) map[string]float64 {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginPos(handle)
	C.wtbt_cta_get_all_position(C.uint64_t(handle))
	return endPos(handle)
}
func (b *NativeBackend) GetPositionAvgPx(handle uint64, stdCode string) float64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_cta_get_position_avgpx(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetPositionProfit(handle uint64, stdCode string) float64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_cta_get_position_profit(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetDetailEnterTime(handle uint64, stdCode, openTag string) uint64 {
	cc, ct := C.CString(stdCode), C.CString(openTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return uint64(C.wtbt_cta_get_detail_entertime(C.uint64_t(handle), cc, ct))
}
func (b *NativeBackend) GetDetailCost(handle uint64, stdCode, openTag string) float64 {
	cc, ct := C.CString(stdCode), C.CString(openTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtbt_cta_get_detail_cost(C.uint64_t(handle), cc, ct))
}
func (b *NativeBackend) GetDetailProfit(handle uint64, stdCode, openTag string, flag int) float64 {
	cc, ct := C.CString(stdCode), C.CString(openTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtbt_cta_get_detail_profit(C.uint64_t(handle), cc, ct, C.int(flag)))
}
func (b *NativeBackend) GetFirstEnterTime(handle uint64, stdCode string) uint64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtbt_cta_get_first_entertime(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetLastEnterTime(handle uint64, stdCode string) uint64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtbt_cta_get_last_entertime(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetLastExitTime(handle uint64, stdCode string) uint64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtbt_cta_get_last_exittime(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetLastEnterPrice(handle uint64, stdCode string) float64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_cta_get_last_enterprice(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetLastEnterTag(handle uint64, stdCode string) string {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return cGoStr(C.wtbt_cta_get_last_entertag(C.uint64_t(handle), cc))
}
func (b *NativeBackend) GetFundData(handle uint64, flag int) float64 {
	return float64(C.wtbt_cta_get_fund_data(C.uint64_t(handle), C.int(flag)))
}
func (b *NativeBackend) GetPrice(stdCode string) float64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_cta_get_price(cc))
}
func (b *NativeBackend) GetDayPrice(stdCode string, flag int) float64 {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_cta_get_day_price(cc, C.int(flag)))
}
func (b *NativeBackend) GetDate() uint32        { return uint32(C.wtbt_cta_get_date()) }
func (b *NativeBackend) GetTime() uint32        { return uint32(C.wtbt_cta_get_time()) }
func (b *NativeBackend) GetTradingDate() uint32 { return uint32(C.wtbt_cta_get_tdate()) }
func (b *NativeBackend) SetPosition(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	cc, ct := C.CString(stdCode), C.CString(userTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_set_position(C.uint64_t(handle), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeBackend) EnterLong(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	cc, ct := C.CString(stdCode), C.CString(userTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_enter_long(C.uint64_t(handle), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeBackend) ExitLong(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	cc, ct := C.CString(stdCode), C.CString(userTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_exit_long(C.uint64_t(handle), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeBackend) EnterShort(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	cc, ct := C.CString(stdCode), C.CString(userTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_enter_short(C.uint64_t(handle), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeBackend) ExitShort(handle uint64, stdCode string, qty float64, userTag string, lp, sp float64) error {
	cc, ct := C.CString(stdCode), C.CString(userTag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_exit_short(C.uint64_t(handle), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeBackend) SubBarEvents(handle uint64, stdCode, period string) error {
	cc, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	C.wtbt_cta_sub_bar_events(C.uint64_t(handle), cc, cp)
	return nil
}
func (b *NativeBackend) SubTicks(handle uint64, stdCode string) error {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_cta_sub_ticks(C.uint64_t(handle), cc)
	return nil
}
func (b *NativeBackend) LogText(handle uint64, level cta.LogLevel, message string) {
	cm := C.CString(message)
	defer C.free(unsafe.Pointer(cm))
	C.wtbt_cta_log_text(C.uint64_t(handle), C.uint32_t(level), cm)
}
func (b *NativeBackend) LoadUserData(handle uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtbt_cta_load_userdata(C.uint64_t(handle), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeBackend) SaveUserData(handle uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtbt_cta_save_userdata(C.uint64_t(handle), ck, cv)
}
func (b *NativeBackend) SetChartKline(handle uint64, stdCode, period string) {
	cc, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	C.wtbt_cta_set_chart_kline(C.uint64_t(handle), cc, cp)
}
func (b *NativeBackend) AddChartMark(handle uint64, price float64, icon, tag string) {
	ci, ct := C.CString(icon), C.CString(tag)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_cta_add_chart_mark(C.uint64_t(handle), C.double(price), ci, ct)
}
func (b *NativeBackend) RegisterIndex(handle uint64, idxName string, indexType uint32) {
	ci := C.CString(idxName)
	defer C.free(unsafe.Pointer(ci))
	C.wtbt_cta_register_index(C.uint64_t(handle), ci, C.uint32_t(indexType))
}
func (b *NativeBackend) RegisterIndexLine(handle uint64, idxName, lineName string, lineType uint32) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtbt_cta_register_index_line(C.uint64_t(handle), ci, cl, C.uint32_t(lineType)))
}
func (b *NativeBackend) AddIndexBaseline(handle uint64, idxName, lineName string, val float64) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtbt_cta_add_index_baseline(C.uint64_t(handle), ci, cl, C.double(val)))
}
func (b *NativeBackend) SetIndexValue(handle uint64, idxName, lineName string, val float64) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtbt_cta_set_index_value(C.uint64_t(handle), ci, cl, C.double(val)))
}

/* ==================== NativeHFTBacktest (WtBtPorter HFT) ==================== */

type NativeHFTBacktest struct{}

func NewNativeHFTBacktest() (HFTBacktestBackend, error) { return &NativeHFTBacktest{}, nil }

func (b *NativeHFTBacktest) Load(libraryPath string) error { return openBt(libraryPath) }
func (b *NativeHFTBacktest) Close() error                  { closeBt(); return nil }
func (b *NativeHFTBacktest) Version() string               { return cGoStr(C.wtbt_get_version()) }
func (b *NativeHFTBacktest) RegisterHFTCallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtbt_register_hft_callbacks()
	return nil
}
func (b *NativeHFTBacktest) InitBacktest(logProfile string, isFile bool, outDir string) error {
	cl, co := C.CString(logProfile), C.CString(outDir)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(co))
	C.wtbt_init_backtest(cl, C.bool(isFile), co)
	return nil
}
func (b *NativeHFTBacktest) ConfigBacktest(cfgFile string, isFile bool) error {
	cc := C.CString(cfgFile)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_config_backtest(cc, C.bool(isFile))
	return nil
}
func (b *NativeHFTBacktest) SetTimeRange(stime, etime uint64) error {
	C.wtbt_set_time_range(C.uint64_t(stime), C.uint64_t(etime))
	return nil
}
func (b *NativeHFTBacktest) EnableTick(enabled bool) error {
	C.wtbt_enable_tick(C.bool(enabled))
	return nil
}
func (b *NativeHFTBacktest) InitHFTMocker(name string, hook bool) (uint64, error) {
	cn := C.CString(name)
	defer C.free(unsafe.Pointer(cn))
	h := uint64(C.wtbt_init_hft_mocker(cn, C.bool(hook)))
	if h == 0 {
		return 0, errors.New("init_hft_mocker returned handle 0")
	}
	return h, nil
}
func (b *NativeHFTBacktest) RunBacktest(needDump, async bool) error {
	if async {
		return errors.New("async backtest is not supported")
	}
	C.wtbt_run_backtest(C.bool(needDump), C.bool(false))
	return takePanicErr()
}
func (b *NativeHFTBacktest) ReleaseBacktest() error { C.wtbt_release_backtest(); return nil }
func (b *NativeHFTBacktest) HFTGetPosition(h uint64, code string, onlyValid bool) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_hft_get_position(C.uint64_t(h), cc, C.bool(onlyValid)))
}
func (b *NativeHFTBacktest) HFTGetPositionProfit(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_hft_get_position_profit(C.uint64_t(h), cc))
}
func (b *NativeHFTBacktest) HFTGetPositionAvgPx(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_hft_get_position_avgpx(C.uint64_t(h), cc))
}
func (b *NativeHFTBacktest) HFTGetUndone(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_hft_get_undone(C.uint64_t(h), cc))
}
func (b *NativeHFTBacktest) HFTGetPrice(code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_hft_get_price(cc))
}
func (b *NativeHFTBacktest) HFTGetDate() uint32 { return uint32(C.wtbt_hft_get_date()) }
func (b *NativeHFTBacktest) HFTGetTime() uint32 { return uint32(C.wtbt_hft_get_time()) }
func (b *NativeHFTBacktest) HFTGetSecs() uint32 { return uint32(C.wtbt_hft_get_secs()) }
func (b *NativeHFTBacktest) HFTGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(h, period)
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtbt_hft_get_bars(C.uint64_t(h), cc, cp, C.uint32_t(cnt))
	return endBars(h), nil
}
func (b *NativeHFTBacktest) HFTGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_hft_get_ticks(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTicks(h), nil
}
func (b *NativeHFTBacktest) HFTGetOrdQue(h uint64, code string, cnt uint32) ([]cta.OrdQue, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginOrdQue(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_hft_get_ordque(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endOrdQue(h), nil
}
func (b *NativeHFTBacktest) HFTGetOrdDtl(h uint64, code string, cnt uint32) ([]cta.OrdDtl, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginOrdDtl(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_hft_get_orddtl(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endOrdDtl(h), nil
}
func (b *NativeHFTBacktest) HFTGetTrans(h uint64, code string, cnt uint32) ([]cta.Trans, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTrans(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_hft_get_trans(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTrans(h), nil
}
func (b *NativeHFTBacktest) HFTSubTicks(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_hft_sub_ticks(C.uint64_t(h), cc)
	return nil
}
func (b *NativeHFTBacktest) HFTSubOrdQue(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_hft_sub_ordque(C.uint64_t(h), cc)
	return nil
}
func (b *NativeHFTBacktest) HFTSubOrdDtl(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_hft_sub_orddtl(C.uint64_t(h), cc)
	return nil
}
func (b *NativeHFTBacktest) HFTSubTrans(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_hft_sub_trans(C.uint64_t(h), cc)
	return nil
}
func (b *NativeHFTBacktest) HFTBuy(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return parseOrderIDs(cGoStr(C.wtbt_hft_buy(C.uint64_t(h), cc, C.double(price), C.double(qty), ct, C.int(flag)))), nil
}
func (b *NativeHFTBacktest) HFTSell(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return parseOrderIDs(cGoStr(C.wtbt_hft_sell(C.uint64_t(h), cc, C.double(price), C.double(qty), ct, C.int(flag)))), nil
}
func (b *NativeHFTBacktest) HFTCancel(h uint64, localID uint32) bool {
	return bool(C.wtbt_hft_cancel(C.uint64_t(h), C.uint32_t(localID)))
}
func (b *NativeHFTBacktest) HFTCancelAll(h uint64, code string, isBuy bool) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return parseOrderIDs(cGoStr(C.wtbt_hft_cancel_all(C.uint64_t(h), cc, C.bool(isBuy)))), nil
}
func (b *NativeHFTBacktest) HFTLogText(h uint64, level cta.LogLevel, msg string) {
	cm := C.CString(msg)
	defer C.free(unsafe.Pointer(cm))
	C.wtbt_hft_log_text(C.uint64_t(h), C.uint32_t(level), cm)
}
func (b *NativeHFTBacktest) HFTLoadUserData(h uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtbt_hft_load_userdata(C.uint64_t(h), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeHFTBacktest) HFTSaveUserData(h uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtbt_hft_save_userdata(C.uint64_t(h), ck, cv)
}

/* ==================== NativeSELBacktest (WtBtPorter SEL) ==================== */

type NativeSELBacktest struct{}

func NewNativeSELBacktest() (SELBacktestBackend, error) { return &NativeSELBacktest{}, nil }

func (b *NativeSELBacktest) Load(libraryPath string) error { return openBt(libraryPath) }
func (b *NativeSELBacktest) Close() error                  { closeBt(); return nil }
func (b *NativeSELBacktest) Version() string               { return cGoStr(C.wtbt_get_version()) }
func (b *NativeSELBacktest) RegisterSELCallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtbt_register_sel_callbacks()
	return nil
}
func (b *NativeSELBacktest) InitBacktest(logProfile string, isFile bool, outDir string) error {
	cl, co := C.CString(logProfile), C.CString(outDir)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(co))
	C.wtbt_init_backtest(cl, C.bool(isFile), co)
	return nil
}
func (b *NativeSELBacktest) ConfigBacktest(cfgFile string, isFile bool) error {
	cc := C.CString(cfgFile)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_config_backtest(cc, C.bool(isFile))
	return nil
}
func (b *NativeSELBacktest) SetTimeRange(stime, etime uint64) error {
	C.wtbt_set_time_range(C.uint64_t(stime), C.uint64_t(etime))
	return nil
}
func (b *NativeSELBacktest) EnableTick(enabled bool) error {
	C.wtbt_enable_tick(C.bool(enabled))
	return nil
}
func (b *NativeSELBacktest) InitSELMocker(name string, date, time uint32, period, trdtpl, session string, slippage int32, ratioSlp bool) (uint64, error) {
	cn, cp, ct, cs := C.CString(name), C.CString(period), C.CString(trdtpl), C.CString(session)
	defer C.free(unsafe.Pointer(cn))
	defer C.free(unsafe.Pointer(cp))
	defer C.free(unsafe.Pointer(ct))
	defer C.free(unsafe.Pointer(cs))
	h := uint64(C.wtbt_init_sel_mocker(cn, C.uint32_t(date), C.uint32_t(time), cp, ct, cs, C.int(slippage), C.bool(ratioSlp)))
	if h == 0 {
		return 0, errors.New("init_sel_mocker returned handle 0")
	}
	return h, nil
}
func (b *NativeSELBacktest) RunBacktest(needDump, async bool) error {
	if async {
		return errors.New("async backtest is not supported")
	}
	C.wtbt_run_backtest(C.bool(needDump), C.bool(false))
	return takePanicErr()
}
func (b *NativeSELBacktest) ReleaseBacktest() error { C.wtbt_release_backtest(); return nil }
func (b *NativeSELBacktest) SELGetPosition(h uint64, code string, onlyValid bool, tag string) float64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtbt_sel_get_position(C.uint64_t(h), cc, C.bool(onlyValid), ct))
}
func (b *NativeSELBacktest) SELSetPosition(h uint64, code string, qty float64, tag string) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtbt_sel_set_position(C.uint64_t(h), cc, C.double(qty), ct)
	return nil
}
func (b *NativeSELBacktest) SELGetAllPositions(h uint64) map[string]float64 {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginPos(h)
	C.wtbt_sel_get_all_position(C.uint64_t(h))
	return endPos(h)
}
func (b *NativeSELBacktest) SELGetPrice(code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_sel_get_price(cc))
}
func (b *NativeSELBacktest) SELGetDayPrice(code string, flag int) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtbt_sel_get_day_price(cc, C.int(flag)))
}
func (b *NativeSELBacktest) SELGetFundData(h uint64, flag int) float64 {
	return float64(C.wtbt_sel_get_fund_data(C.uint64_t(h), C.int(flag)))
}
func (b *NativeSELBacktest) SELGetDate() uint32        { return uint32(C.wtbt_sel_get_date()) }
func (b *NativeSELBacktest) SELGetTime() uint32        { return uint32(C.wtbt_sel_get_time()) }
func (b *NativeSELBacktest) SELGetTradingDate() uint32 { return uint32(C.wtbt_sel_get_tdate()) }
func (b *NativeSELBacktest) SELGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(h, period)
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtbt_sel_get_bars(C.uint64_t(h), cc, cp, C.uint32_t(cnt))
	return endBars(h), nil
}
func (b *NativeSELBacktest) SELGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtbt_sel_get_ticks(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTicks(h), nil
}
func (b *NativeSELBacktest) SELSubTicks(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtbt_sel_sub_ticks(C.uint64_t(h), cc)
	return nil
}
func (b *NativeSELBacktest) SELLogText(h uint64, level cta.LogLevel, msg string) {
	cm := C.CString(msg)
	defer C.free(unsafe.Pointer(cm))
	C.wtbt_sel_log_text(C.uint64_t(h), C.uint32_t(level), cm)
}
func (b *NativeSELBacktest) SELLoadUserData(h uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtbt_sel_load_userdata(C.uint64_t(h), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeSELBacktest) SELSaveUserData(h uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtbt_sel_save_userdata(C.uint64_t(h), ck, cv)
}

/* ==================== NativeOnlineBackend (WtPorter) ==================== */

type NativeOnlineBackend struct{}

func NewNativeOnlineBackend() (OnlineBackend, error) { return &NativeOnlineBackend{}, nil }

func (b *NativeOnlineBackend) Load(libraryPath string) error { return openRt(libraryPath) }
func (b *NativeOnlineBackend) Close() error                  { closeRt(); return nil }
func (b *NativeOnlineBackend) Version() string               { return cGoStr(C.wtrt_get_version()) }
func (b *NativeOnlineBackend) GetRawStdCode(stdCode string) string {
	cc := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cc))
	return cGoStr(C.wtrt_get_raw_stdcode(cc))
}
func (b *NativeOnlineBackend) RegisterCTACallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtrt_register_cta_callbacks()
	return nil
}
func (b *NativeOnlineBackend) RegisterSELCallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtrt_register_sel_callbacks()
	return nil
}
func (b *NativeOnlineBackend) RegisterHFTCallbacks(cb Callbacks) error {
	setCallbacks(cb)
	C.wtrt_register_hft_callbacks()
	return nil
}
func (b *NativeOnlineBackend) RegisterParserCallbacks(cb Callbacks) error {
	gState.mu.Lock()
	gState.callbacks.OnParserEvent = cb.OnParserEvent
	gState.callbacks.OnParserSub = cb.OnParserSub
	gState.mu.Unlock()
	C.wtrt_register_parser_callbacks()
	return nil
}
func (b *NativeOnlineBackend) RegisterExecCallbacks(cb Callbacks) error {
	gState.mu.Lock()
	gState.callbacks.OnExecInit = cb.OnExecInit
	gState.callbacks.OnExecCmd = cb.OnExecCmd
	gState.mu.Unlock()
	C.wtrt_register_exec_callbacks()
	return nil
}
func (b *NativeOnlineBackend) InitPorter(logCfg string, isFile bool, genDir string) error {
	cl, cg := C.CString(logCfg), C.CString(genDir)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(cg))
	C.wtrt_init_porter(cl, C.bool(isFile), cg)
	return nil
}
func (b *NativeOnlineBackend) ConfigPorter(cfgFile string, isFile bool) error {
	cc := C.CString(cfgFile)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_config_porter(cc, C.bool(isFile))
	return nil
}
func (b *NativeOnlineBackend) RunPorter(async bool) error {
	C.wtrt_run_porter(C.bool(async))
	return takePanicErr()
}
func (b *NativeOnlineBackend) ReleasePorter() error {
	C.wtrt_release_porter()
	return nil
}
func (b *NativeOnlineBackend) CreateExtParser(id string) bool {
	ci := C.CString(id)
	defer C.free(unsafe.Pointer(ci))
	return bool(C.wtrt_create_ext_parser(ci))
}
func (b *NativeOnlineBackend) CreateExtExecuter(id string) bool {
	ci := C.CString(id)
	defer C.free(unsafe.Pointer(ci))
	return bool(C.wtrt_create_ext_executer(ci))
}
func (b *NativeOnlineBackend) ParserPushQuote(id string, tick cta.Tick, procFlag uint32) error {
	ci := C.CString(id)
	defer C.free(unsafe.Pointer(ci))
	ct := tickToC(tick)
	C.wtrt_parser_push_quote(ci, &ct, C.uint32_t(procFlag))
	return nil
}
func (b *NativeOnlineBackend) CreateCTAContext(name string, slippage int32) (uint64, error) {
	cn := C.CString(name)
	defer C.free(unsafe.Pointer(cn))
	h := uint64(C.wtrt_create_cta_context(cn, C.int(slippage)))
	if h == 0 {
		return 0, errors.New("create_cta_context returned handle 0")
	}
	return h, nil
}
func (b *NativeOnlineBackend) CreateSELContext(name string, date, time uint32, period, trdtpl, session string, slippage int32) (uint64, error) {
	cn, cp, ct, cs := C.CString(name), C.CString(period), C.CString(trdtpl), C.CString(session)
	defer C.free(unsafe.Pointer(cn))
	defer C.free(unsafe.Pointer(cp))
	defer C.free(unsafe.Pointer(ct))
	defer C.free(unsafe.Pointer(cs))
	h := uint64(C.wtrt_create_sel_context(cn, C.uint32_t(date), C.uint32_t(time), cp, ct, cs, C.int(slippage)))
	if h == 0 {
		return 0, errors.New("create_sel_context returned handle 0")
	}
	return h, nil
}
func (b *NativeOnlineBackend) CreateHFTContext(name, trader string, agent bool, slippage int32) (uint64, error) {
	cn, ct := C.CString(name), C.CString(trader)
	defer C.free(unsafe.Pointer(cn))
	defer C.free(unsafe.Pointer(ct))
	h := uint64(C.wtrt_create_hft_context(cn, ct, C.bool(agent), C.int(slippage)))
	if h == 0 {
		return 0, errors.New("create_hft_context returned handle 0")
	}
	return h, nil
}

/* Online CTA */
func (b *NativeOnlineBackend) CTAGetBars(h uint64, code, period string, cnt uint32, isMain bool) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(h, period)
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtrt_cta_get_bars(C.uint64_t(h), cc, cp, C.uint32_t(cnt), C.bool(isMain))
	return endBars(h), nil
}
func (b *NativeOnlineBackend) CTAGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_cta_get_ticks(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTicks(h), nil
}
func (b *NativeOnlineBackend) CTAGetPosition(h uint64, code string, onlyValid bool, tag string) float64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtrt_cta_get_position(C.uint64_t(h), cc, C.bool(onlyValid), ct))
}
func (b *NativeOnlineBackend) CTAGetAllPositions(h uint64) map[string]float64 {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginPos(h)
	C.wtrt_cta_get_all_position(C.uint64_t(h))
	return endPos(h)
}
func (b *NativeOnlineBackend) CTAGetPositionAvgPx(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_cta_get_position_avgpx(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetPositionProfit(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_cta_get_position_profit(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetDetailEnterTime(h uint64, code, tag string) uint64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return uint64(C.wtrt_cta_get_detail_entertime(C.uint64_t(h), cc, ct))
}
func (b *NativeOnlineBackend) CTAGetDetailCost(h uint64, code, tag string) float64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtrt_cta_get_detail_cost(C.uint64_t(h), cc, ct))
}
func (b *NativeOnlineBackend) CTAGetDetailProfit(h uint64, code, tag string, flag int) float64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtrt_cta_get_detail_profit(C.uint64_t(h), cc, ct, C.int(flag)))
}
func (b *NativeOnlineBackend) CTAGetFirstEnterTime(h uint64, code string) uint64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtrt_cta_get_first_entertime(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetLastEnterTime(h uint64, code string) uint64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtrt_cta_get_last_entertime(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetLastExitTime(h uint64, code string) uint64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return uint64(C.wtrt_cta_get_last_exittime(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetLastEnterPrice(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_cta_get_last_enterprice(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetLastEnterTag(h uint64, code string) string {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return cGoStr(C.wtrt_cta_get_last_entertag(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) CTAGetFundData(h uint64, flag int) float64 {
	return float64(C.wtrt_cta_get_fund_data(C.uint64_t(h), C.int(flag)))
}
func (b *NativeOnlineBackend) CTAGetPrice(code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_cta_get_price(cc))
}
func (b *NativeOnlineBackend) CTAGetDayPrice(code string, flag int) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_cta_get_day_price(cc, C.int(flag)))
}
func (b *NativeOnlineBackend) CTAGetDate() uint32        { return uint32(C.wtrt_cta_get_date()) }
func (b *NativeOnlineBackend) CTAGetTime() uint32        { return uint32(C.wtrt_cta_get_time()) }
func (b *NativeOnlineBackend) CTAGetTradingDate() uint32 { return uint32(C.wtrt_cta_get_tdate()) }
func (b *NativeOnlineBackend) CTASetPosition(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_set_position(C.uint64_t(h), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeOnlineBackend) CTAEnterLong(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_enter_long(C.uint64_t(h), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeOnlineBackend) CTAExitLong(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_exit_long(C.uint64_t(h), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeOnlineBackend) CTAEnterShort(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_enter_short(C.uint64_t(h), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeOnlineBackend) CTAExitShort(h uint64, code string, qty float64, tag string, lp, sp float64) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_exit_short(C.uint64_t(h), cc, C.double(qty), ct, C.double(lp), C.double(sp))
	return nil
}
func (b *NativeOnlineBackend) CTASubBarEvents(h uint64, code, period string) error {
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	C.wtrt_cta_sub_bar_events(C.uint64_t(h), cc, cp)
	return nil
}
func (b *NativeOnlineBackend) CTASubTicks(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_cta_sub_ticks(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) CTALogText(h uint64, level cta.LogLevel, msg string) {
	cm := C.CString(msg)
	defer C.free(unsafe.Pointer(cm))
	C.wtrt_cta_log_text(C.uint64_t(h), C.uint32_t(level), cm)
}
func (b *NativeOnlineBackend) CTALoadUserData(h uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtrt_cta_load_userdata(C.uint64_t(h), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeOnlineBackend) CTASaveUserData(h uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtrt_cta_save_userdata(C.uint64_t(h), ck, cv)
}
func (b *NativeOnlineBackend) CTASetChartKline(h uint64, code, period string) {
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	C.wtrt_cta_set_chart_kline(C.uint64_t(h), cc, cp)
}
func (b *NativeOnlineBackend) CTAAddChartMark(h uint64, price float64, icon, tag string) {
	ci, ct := C.CString(icon), C.CString(tag)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_cta_add_chart_mark(C.uint64_t(h), C.double(price), ci, ct)
}
func (b *NativeOnlineBackend) CTARegisterIndex(h uint64, idxName string, indexType uint32) {
	ci := C.CString(idxName)
	defer C.free(unsafe.Pointer(ci))
	C.wtrt_cta_register_index(C.uint64_t(h), ci, C.uint32_t(indexType))
}
func (b *NativeOnlineBackend) CTARegisterIndexLine(h uint64, idxName, lineName string, lineType uint32) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtrt_cta_register_index_line(C.uint64_t(h), ci, cl, C.uint32_t(lineType)))
}
func (b *NativeOnlineBackend) CTAAddIndexBaseline(h uint64, idxName, lineName string, val float64) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtrt_cta_add_index_baseline(C.uint64_t(h), ci, cl, C.double(val)))
}
func (b *NativeOnlineBackend) CTASetIndexValue(h uint64, idxName, lineName string, val float64) bool {
	ci, cl := C.CString(idxName), C.CString(lineName)
	defer C.free(unsafe.Pointer(ci))
	defer C.free(unsafe.Pointer(cl))
	return bool(C.wtrt_cta_set_index_value(C.uint64_t(h), ci, cl, C.double(val)))
}

/* Online HFT */
func (b *NativeOnlineBackend) HFTGetPosition(h uint64, code string, onlyValid bool) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_hft_get_position(C.uint64_t(h), cc, C.bool(onlyValid)))
}
func (b *NativeOnlineBackend) HFTGetPositionProfit(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_hft_get_position_profit(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) HFTGetPositionAvgPx(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_hft_get_position_avgpx(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) HFTGetUndone(h uint64, code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_hft_get_undone(C.uint64_t(h), cc))
}
func (b *NativeOnlineBackend) HFTGetPrice(code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_hft_get_price(cc))
}
func (b *NativeOnlineBackend) HFTGetDate() uint32 { return uint32(C.wtrt_hft_get_date()) }
func (b *NativeOnlineBackend) HFTGetTime() uint32 { return uint32(C.wtrt_hft_get_time()) }
func (b *NativeOnlineBackend) HFTGetSecs() uint32 { return uint32(C.wtrt_hft_get_secs()) }
func (b *NativeOnlineBackend) HFTGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(h, period)
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtrt_hft_get_bars(C.uint64_t(h), cc, cp, C.uint32_t(cnt))
	return endBars(h), nil
}
func (b *NativeOnlineBackend) HFTGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_hft_get_ticks(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTicks(h), nil
}
func (b *NativeOnlineBackend) HFTGetOrdQue(h uint64, code string, cnt uint32) ([]cta.OrdQue, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginOrdQue(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_hft_get_ordque(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endOrdQue(h), nil
}
func (b *NativeOnlineBackend) HFTGetOrdDtl(h uint64, code string, cnt uint32) ([]cta.OrdDtl, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginOrdDtl(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_hft_get_orddtl(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endOrdDtl(h), nil
}
func (b *NativeOnlineBackend) HFTGetTrans(h uint64, code string, cnt uint32) ([]cta.Trans, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTrans(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_hft_get_trans(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTrans(h), nil
}
func (b *NativeOnlineBackend) HFTSubTicks(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_hft_sub_ticks(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) HFTSubOrdQue(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_hft_sub_ordque(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) HFTSubOrdDtl(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_hft_sub_orddtl(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) HFTSubTrans(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_hft_sub_trans(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) HFTBuy(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return parseOrderIDs(cGoStr(C.wtrt_hft_buy(C.uint64_t(h), cc, C.double(price), C.double(qty), ct, C.int(flag)))), nil
}
func (b *NativeOnlineBackend) HFTSell(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return parseOrderIDs(cGoStr(C.wtrt_hft_sell(C.uint64_t(h), cc, C.double(price), C.double(qty), ct, C.int(flag)))), nil
}
func (b *NativeOnlineBackend) HFTCancel(h uint64, localID uint32) bool {
	return bool(C.wtrt_hft_cancel(C.uint64_t(h), C.uint32_t(localID)))
}
func (b *NativeOnlineBackend) HFTCancelAll(h uint64, code string, isBuy bool) ([]uint32, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return parseOrderIDs(cGoStr(C.wtrt_hft_cancel_all(C.uint64_t(h), cc, C.bool(isBuy)))), nil
}
func (b *NativeOnlineBackend) HFTLogText(h uint64, level cta.LogLevel, msg string) {
	cm := C.CString(msg)
	defer C.free(unsafe.Pointer(cm))
	C.wtrt_hft_log_text(C.uint64_t(h), C.uint32_t(level), cm)
}
func (b *NativeOnlineBackend) HFTLoadUserData(h uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtrt_hft_load_userdata(C.uint64_t(h), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeOnlineBackend) HFTSaveUserData(h uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtrt_hft_save_userdata(C.uint64_t(h), ck, cv)
}

/* Online SEL */
func (b *NativeOnlineBackend) SELGetPosition(h uint64, code string, onlyValid bool, tag string) float64 {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	return float64(C.wtrt_sel_get_position(C.uint64_t(h), cc, C.bool(onlyValid), ct))
}
func (b *NativeOnlineBackend) SELSetPosition(h uint64, code string, qty float64, tag string) error {
	cc, ct := C.CString(code), C.CString(tag)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(ct))
	C.wtrt_sel_set_position(C.uint64_t(h), cc, C.double(qty), ct)
	return nil
}
func (b *NativeOnlineBackend) SELGetAllPositions(h uint64) map[string]float64 {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginPos(h)
	C.wtrt_sel_get_all_position(C.uint64_t(h))
	return endPos(h)
}
func (b *NativeOnlineBackend) SELGetPrice(code string) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_sel_get_price(cc))
}
func (b *NativeOnlineBackend) SELGetDayPrice(code string, flag int) float64 {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	return float64(C.wtrt_sel_get_day_price(cc, C.int(flag)))
}
func (b *NativeOnlineBackend) SELGetFundData(h uint64, flag int) float64 {
	return float64(C.wtrt_sel_get_fund_data(C.uint64_t(h), C.int(flag)))
}
func (b *NativeOnlineBackend) SELGetDate() uint32        { return uint32(C.wtrt_sel_get_date()) }
func (b *NativeOnlineBackend) SELGetTime() uint32        { return uint32(C.wtrt_sel_get_time()) }
func (b *NativeOnlineBackend) SELGetTradingDate() uint32 { return uint32(C.wtrt_sel_get_tdate()) }
func (b *NativeOnlineBackend) SELGetBars(h uint64, code, period string, cnt uint32) ([]cta.Bar, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginBars(h, period)
	cc, cp := C.CString(code), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtrt_sel_get_bars(C.uint64_t(h), cc, cp, C.uint32_t(cnt))
	return endBars(h), nil
}
func (b *NativeOnlineBackend) SELGetTicks(h uint64, code string, cnt uint32) ([]cta.Tick, error) {
	gState.queryMu.Lock()
	defer gState.queryMu.Unlock()
	beginTicks(h)
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	_ = C.wtrt_sel_get_ticks(C.uint64_t(h), cc, C.uint32_t(cnt))
	return endTicks(h), nil
}
func (b *NativeOnlineBackend) SELSubTicks(h uint64, code string) error {
	cc := C.CString(code)
	defer C.free(unsafe.Pointer(cc))
	C.wtrt_sel_sub_ticks(C.uint64_t(h), cc)
	return nil
}
func (b *NativeOnlineBackend) SELLogText(h uint64, level cta.LogLevel, msg string) {
	cm := C.CString(msg)
	defer C.free(unsafe.Pointer(cm))
	C.wtrt_sel_log_text(C.uint64_t(h), C.uint32_t(level), cm)
}
func (b *NativeOnlineBackend) SELLoadUserData(h uint64, key, defVal string) string {
	ck, cd := C.CString(key), C.CString(defVal)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cd))
	res := C.wtrt_sel_load_userdata(C.uint64_t(h), ck, cd)
	if res == nil {
		return defVal
	}
	return C.GoString(res)
}
func (b *NativeOnlineBackend) SELSaveUserData(h uint64, key, val string) {
	ck, cv := C.CString(key), C.CString(val)
	defer C.free(unsafe.Pointer(ck))
	defer C.free(unsafe.Pointer(cv))
	C.wtrt_sel_save_userdata(C.uint64_t(h), ck, cv)
}

/* ==================== CGO Exported Callbacks ==================== */

func capturePanic(name string) {
	if r := recover(); r != nil {
		err := fmt.Errorf("panic in callback %s: %v", name, r)
		gState.mu.Lock()
		if gState.panicErr == nil {
			gState.panicErr = err
		}
		onPanic := gState.callbacks.OnPanic
		gState.mu.Unlock()
		if onPanic != nil {
			func() {
				defer func() { _ = recover() }()
				onPanic(err)
			}()
		}
	}
}

//export goWTOnEvent
func goWTOnEvent(evtId, curDate, curTime C.uint32_t) {
	defer capturePanic("OnEvent")
	gState.mu.Lock()
	fn := gState.callbacks.OnEvent
	gState.mu.Unlock()
	if fn != nil {
		fn(uint32(evtId), uint32(curDate), uint32(curTime))
	}
}

//export goWTOnInit
func goWTOnInit(handle C.uint64_t) {
	defer capturePanic("OnInit")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnInit
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle))
}

//export goWTOnSessionEvent
func goWTOnSessionEvent(handle C.uint64_t, curTDate C.uint32_t, isBegin C.int) {
	defer capturePanic("OnSessionEvent")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnSessionEvent
	gState.mu.Unlock()
	if fn == nil || (aborted && isBegin != 0) {
		return
	}
	fn(uint64(handle), uint32(curTDate), isBegin != 0)
}

//export goWTOnTick
func goWTOnTick(handle C.uint64_t, stdCode *C.char, tick *C.WT_WTSTickStruct) {
	defer capturePanic("OnTick")
	if tick == nil {
		return
	}
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnTick
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), copyTick(tick))
}

//export goWTOnBar
func goWTOnBar(handle C.uint64_t, stdCode *C.char, period *C.char, bar *C.WT_WTSBarStruct) {
	defer capturePanic("OnBar")
	if bar == nil {
		return
	}
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnBar
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	per := cGoStr(period)
	fn(uint64(handle), cGoStr(stdCode), per, copyBar(bar, per))
}

//export goWTOnCalculate
func goWTOnCalculate(handle C.uint64_t, curDate, curTime C.uint32_t) {
	defer capturePanic("OnCalculate")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnCalculate
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), uint32(curDate), uint32(curTime))
}

//export goWTOnCondTrigger
func goWTOnCondTrigger(handle C.uint64_t, stdCode *C.char, target, price C.double, userTag *C.char) {
	defer capturePanic("OnCondTrigger")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnCondTriggered
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), float64(target), float64(price), cGoStr(userTag))
}

//export goWTOnGetBars
func goWTOnGetBars(handle C.uint64_t, stdCode *C.char, period *C.char, bars *C.WT_WTSBarStruct, count C.uint32_t, isLast C.int) {
	defer capturePanic("OnGetBars")
	_, _ = stdCode, isLast
	if bars == nil || count == 0 {
		return
	}
	h := uint64(handle)
	per := cGoStr(period)
	src := unsafe.Slice(bars, int(count))
	gState.mu.Lock()
	if per == "" {
		per = gState.barPeriod[h]
	}
	dst := gState.barCollect[h]
	for i := range src {
		dst = append(dst, copyBar(&src[i], per))
	}
	gState.barCollect[h] = dst
	gState.mu.Unlock()
}

//export goWTOnGetTicks
func goWTOnGetTicks(handle C.uint64_t, stdCode *C.char, ticks *C.WT_WTSTickStruct, count C.uint32_t, isLast C.int) {
	defer capturePanic("OnGetTicks")
	_, _ = stdCode, isLast
	if ticks == nil || count == 0 {
		return
	}
	h := uint64(handle)
	src := unsafe.Slice(ticks, int(count))
	gState.mu.Lock()
	dst := gState.tickCollect[h]
	for i := range src {
		dst = append(dst, copyTick(&src[i]))
	}
	gState.tickCollect[h] = dst
	gState.mu.Unlock()
}

//export goWTOnGetPosition
func goWTOnGetPosition(handle C.uint64_t, stdCode *C.char, position C.double, isLast C.int) {
	defer capturePanic("OnGetPosition")
	_ = isLast
	code := cGoStr(stdCode)
	if code == "" {
		return
	}
	h := uint64(handle)
	gState.mu.Lock()
	if m := gState.posCollect[h]; m != nil {
		m[code] = float64(position)
	}
	gState.mu.Unlock()
}

//export goWTOnOrdQue
func goWTOnOrdQue(handle C.uint64_t, stdCode *C.char, q *C.WT_WTSOrdQueStruct) {
	defer capturePanic("OnOrdQue")
	if q == nil {
		return
	}
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnOrdQue
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), copyOrdQue(q))
}

//export goWTOnGetOrdQue
func goWTOnGetOrdQue(handle C.uint64_t, stdCode *C.char, q *C.WT_WTSOrdQueStruct, count C.uint32_t, isLast C.int) {
	defer capturePanic("OnGetOrdQue")
	_, _ = stdCode, isLast
	if q == nil || count == 0 {
		return
	}
	h := uint64(handle)
	src := unsafe.Slice(q, int(count))
	gState.mu.Lock()
	dst := gState.queCollect[h]
	for i := range src {
		dst = append(dst, copyOrdQue(&src[i]))
	}
	gState.queCollect[h] = dst
	gState.mu.Unlock()
}

//export goWTOnOrdDtl
func goWTOnOrdDtl(handle C.uint64_t, stdCode *C.char, d *C.WT_WTSOrdDtlStruct) {
	defer capturePanic("OnOrdDtl")
	if d == nil {
		return
	}
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnOrdDtl
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), copyOrdDtl(d))
}

//export goWTOnGetOrdDtl
func goWTOnGetOrdDtl(handle C.uint64_t, stdCode *C.char, d *C.WT_WTSOrdDtlStruct, count C.uint32_t, isLast C.int) {
	defer capturePanic("OnGetOrdDtl")
	_, _ = stdCode, isLast
	if d == nil || count == 0 {
		return
	}
	h := uint64(handle)
	src := unsafe.Slice(d, int(count))
	gState.mu.Lock()
	dst := gState.dtlCollect[h]
	for i := range src {
		dst = append(dst, copyOrdDtl(&src[i]))
	}
	gState.dtlCollect[h] = dst
	gState.mu.Unlock()
}

//export goWTOnTrans
func goWTOnTrans(handle C.uint64_t, stdCode *C.char, t *C.WT_WTSTransStruct) {
	defer capturePanic("OnTrans")
	if t == nil {
		return
	}
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnTrans
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), copyTrans(t))
}

//export goWTOnGetTrans
func goWTOnGetTrans(handle C.uint64_t, stdCode *C.char, t *C.WT_WTSTransStruct, count C.uint32_t, isLast C.int) {
	defer capturePanic("OnGetTrans")
	_, _ = stdCode, isLast
	if t == nil || count == 0 {
		return
	}
	h := uint64(handle)
	src := unsafe.Slice(t, int(count))
	gState.mu.Lock()
	dst := gState.trnCollect[h]
	for i := range src {
		dst = append(dst, copyTrans(&src[i]))
	}
	gState.trnCollect[h] = dst
	gState.mu.Unlock()
}

//export goWTOnHftChannel
func goWTOnHftChannel(handle C.uint64_t, trader *C.char, evtId C.uint32_t) {
	defer capturePanic("OnHftChannel")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnHftChannel
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(trader), uint32(evtId))
}

//export goWTOnHftOrd
func goWTOnHftOrd(handle C.uint64_t, localId C.uint32_t, stdCode *C.char, isBuy C.int, totalQty, leftQty, price C.double, isCanceled C.int, userTag *C.char) {
	defer capturePanic("OnHftOrder")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnHftOrder
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), uint32(localId), cGoStr(stdCode), isBuy != 0, float64(totalQty), float64(leftQty), float64(price), isCanceled != 0, cGoStr(userTag))
}

//export goWTOnHftTrd
func goWTOnHftTrd(handle C.uint64_t, localId C.uint32_t, stdCode *C.char, isBuy C.int, vol, price C.double, userTag *C.char) {
	defer capturePanic("OnHftTrade")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnHftTrade
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), uint32(localId), cGoStr(stdCode), isBuy != 0, float64(vol), float64(price), cGoStr(userTag))
}

//export goWTOnHftEntrust
func goWTOnHftEntrust(handle C.uint64_t, localId C.uint32_t, stdCode *C.char, ok C.int, message, userTag *C.char) {
	defer capturePanic("OnHftEntrust")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnHftEntrust
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), uint32(localId), cGoStr(stdCode), ok != 0, cGoStr(message), cGoStr(userTag))
}

//export goWTOnHftPos
func goWTOnHftPos(handle C.uint64_t, stdCode *C.char, isLong C.int, preVol, preAvail, newVol, newAvail C.double) {
	defer capturePanic("OnHftPos")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnHftPos
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint64(handle), cGoStr(stdCode), isLong != 0, float64(preVol), float64(preAvail), float64(newVol), float64(newAvail))
}

//export goWTOnParserEvt
func goWTOnParserEvt(evtId C.uint32_t, id *C.char) {
	defer capturePanic("OnParserEvent")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnParserEvent
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(uint32(evtId), cGoStr(id))
}

//export goWTOnParserSub
func goWTOnParserSub(id, fullCode *C.char, isForSub C.int) {
	defer capturePanic("OnParserSub")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnParserSub
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(cGoStr(id), cGoStr(fullCode), isForSub != 0)
}

//export goWTOnExecInit
func goWTOnExecInit(id *C.char) {
	defer capturePanic("OnExecInit")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnExecInit
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(cGoStr(id))
}

//export goWTOnExecCmd
func goWTOnExecCmd(id, stdCode *C.char, targetPos C.double) {
	defer capturePanic("OnExecCmd")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnExecCmd
	gState.mu.Unlock()
	if aborted || fn == nil {
		return
	}
	fn(cGoStr(id), cGoStr(stdCode), float64(targetPos))
}

//export goWTOnLoadFnlBars
func goWTOnLoadFnlBars(stdCode, period *C.char) C.int {
	defer capturePanic("OnLoadFinalBars")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnLoadFinalBars
	gState.mu.Unlock()
	if aborted || fn == nil {
		return 0
	}
	bars, ok := fn(cGoStr(stdCode), cGoStr(period))
	if !ok || len(bars) == 0 {
		return 0
	}
	sz := C.size_t(len(bars)) * C.size_t(unsafe.Sizeof(C.WT_WTSBarStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return 0
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSBarStruct)(buf), len(bars))
	for i := range bars {
		dst[i] = barToC(bars[i])
	}
	C.wtbt_feed_raw_bars((*C.WT_WTSBarStruct)(buf), C.uint32_t(len(bars)))
	return 1
}

//export goWTOnLoadRawBars
func goWTOnLoadRawBars(stdCode, period *C.char) C.int {
	defer capturePanic("OnLoadRawBars")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnLoadRawBars
	gState.mu.Unlock()
	if aborted || fn == nil {
		return 0
	}
	bars, ok := fn(cGoStr(stdCode), cGoStr(period))
	if !ok || len(bars) == 0 {
		return 0
	}
	sz := C.size_t(len(bars)) * C.size_t(unsafe.Sizeof(C.WT_WTSBarStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return 0
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSBarStruct)(buf), len(bars))
	for i := range bars {
		dst[i] = barToC(bars[i])
	}
	C.wtbt_feed_raw_bars((*C.WT_WTSBarStruct)(buf), C.uint32_t(len(bars)))
	return 1
}

//export goWTOnLoadAdjFactors
func goWTOnLoadAdjFactors(stdCode *C.char) C.int {
	defer capturePanic("OnLoadAdjFactors")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnLoadAdjFactors
	gState.mu.Unlock()
	if aborted || fn == nil {
		return 0
	}
	_, _, _ = fn(cGoStr(stdCode))
	// Note: feed_adj_factors is declared in WtBtPorter.h but not exported in WtBtPorter.cpp.
	return 0
}

//export goWTOnLoadRawTicks
func goWTOnLoadRawTicks(stdCode *C.char, uDate C.uint32_t) C.int {
	defer capturePanic("OnLoadRawTicks")
	gState.mu.Lock()
	aborted := gState.panicErr != nil
	fn := gState.callbacks.OnLoadRawTicks
	gState.mu.Unlock()
	if aborted || fn == nil {
		return 0
	}
	ticks, ok := fn(cGoStr(stdCode), uint32(uDate))
	if !ok || len(ticks) == 0 {
		return 0
	}
	sz := C.size_t(len(ticks)) * C.size_t(unsafe.Sizeof(C.WT_WTSTickStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return 0
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSTickStruct)(buf), len(ticks))
	for i := range ticks {
		dst[i] = tickToC(ticks[i])
	}
	C.wtbt_feed_raw_ticks((*C.WT_WTSTickStruct)(buf), C.uint32_t(len(ticks)))
	return 1
}
