//go:build cgo && (linux || windows)

package tools

/*
#cgo linux LDFLAGS: -ldl
#include <stdlib.h>
#include "../porter/cbridge.h"

int wtdh_open(const char* path, char* errBuf, size_t errCap);
uint32_t wtdh_read_dsb_bars(const char* f);
uint32_t wtdh_read_dsb_ticks(const char* f);
uint32_t wtdh_read_dmb_bars(const char* f);
uint32_t wtdh_read_dmb_ticks(const char* f);
uint32_t wtdh_read_dsb_ordque(const char* f);
uint32_t wtdh_read_dsb_orddtl(const char* f);
uint32_t wtdh_read_dsb_trans(const char* f);
bool wtdh_store_bars(const char* f, WT_WTSBarStruct* b, int c, const char* p);
bool wtdh_store_ticks(const char* f, WT_WTSTickStruct* t, int c);
bool wtdh_store_ordque(const char* f, WT_WTSOrdQueStruct* q, int c);
bool wtdh_store_orddtl(const char* f, WT_WTSOrdDtlStruct* d, int c);
bool wtdh_store_trans(const char* f, WT_WTSTransStruct* x, int c);
void wtdh_dump_bars(const char* b, const char* c, const char* fl);
void wtdh_dump_ticks(const char* b, const char* c, const char* fl);
void wtdh_trans_csv_bars(const char* c, const char* b, const char* p);
uint32_t wtdh_resample_bars(const char* f, uint64_t s, uint64_t e, const char* p, uint32_t t, const char* sess);

int wtmq_open(const char* path, char* errBuf, size_t errCap);
uint32_t wtmq_create_server(const char* url, bool confirm);
void wtmq_destroy_server(uint32_t id);
void wtmq_publish(uint32_t id, const char* topic, const char* data, uint32_t len);
uint32_t wtmq_create_client(const char* url);
void wtmq_destroy_client(uint32_t id);
void wtmq_subscribe(uint32_t id, const char* topic);
void wtmq_start_client(uint32_t id);

int wtsv_open(const char* path, char* errBuf, size_t errCap);
void wtsv_init(const char* cfgFile, bool isFile, const char* logCfg);
const char* wtsv_version(void);
uint32_t wtsv_get_bars_by_count(const char* code, const char* period, uint32_t count, uint64_t endTime);
uint32_t wtsv_get_bars_by_range(const char* code, const char* period, uint64_t beginTime, uint64_t endTime);
uint32_t wtsv_get_bars_by_date(const char* code, const char* period, uint32_t uDate);
uint32_t wtsv_get_ticks_by_count(const char* code, uint32_t count, uint64_t endTime);
uint32_t wtsv_get_ticks_by_range(const char* code, uint64_t beginTime, uint64_t endTime);
uint32_t wtsv_get_ticks_by_date(const char* code, uint32_t uDate);
void wtsv_clear_cache(void);

int wtdp_open(const char* path, char* errBuf, size_t errCap);
void wtdp_init(const char* cfgFile, const char* logCfg, bool bCfgFile, bool bLogCfgFile);
void wtdp_start(bool async);
const char* wtdp_version(void);
bool wtdp_create_ext_parser(const char* id);
void wtdp_register_parser_callbacks(void);
void wtdp_parser_push_quote(const char* id, WT_WTSTickStruct* t, uint32_t flag);
bool wtdp_create_ext_dumper(const char* id);
void wtdp_register_extended_dumper(void);
int wtdp_get_version(const char* path, char* out, size_t outCap, char* errBuf, size_t errCap);

int wtex_open(const char* path, char* errBuf, size_t errCap);
void wtex_init_exec(const char* logCfg, bool isFile);
void wtex_config_exec(const char* cfgFile, bool isFile);
void wtex_run_exec(void);
const char* wtex_version(void);
void wtex_release_exec(void);
void wtex_set_position(const char* code, double targetPos);
void wtex_commit_positions(void);
int wtex_get_version(const char* path, char* out, size_t outCap, char* errBuf, size_t errCap);

int wttd_open(const char* path, char* errBuf, size_t errCap);
void wttd_register_callbacks(void);
void wttd_init(const char* logProfile);
bool wttd_config(const char* cfgFile, bool isFile);
void wttd_run(bool bOnce);
void wttd_release(void);
*/
import "C"

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
	"unsafe"

	"wondertrader/wtgo/pkg/cta"
)

var (
	tOpMu   sync.Mutex
	tMu     sync.Mutex
	tBars   []cta.Bar
	tPeriod string
	tTicks  []cta.Tick
	tOrdQue []cta.OrdQue
	tOrdDtl []cta.OrdDtl
	tTrans  []cta.Trans
	tMQMsgs []MQMessage

	dpMu     sync.Mutex
	dpRes    DtPorterResult
	tdMu     sync.Mutex
	tdRes    TraderDumpResult
	svMu     sync.Mutex
	svInited bool
)

func cFixed(ptr *C.char, maxLen int) string {
	raw := unsafe.Slice((*byte)(unsafe.Pointer(ptr)), maxLen)
	n := 0
	for n < len(raw) && raw[n] != 0 {
		n++
	}
	return string(raw[:n])
}

func writeFixed(dst *C.char, maxLen int, s string) {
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

//export goDtGetBars
func goDtGetBars(bars *C.WT_WTSBarStruct, count C.uint32_t, isLast C.int) {
	_ = isLast
	if bars == nil || count == 0 {
		return
	}
	src := unsafe.Slice(bars, int(count))
	tMu.Lock()
	for i := range src {
		d, rt := uint32(src[i].date), uint64(src[i].time)
		per := tPeriod
		if per == "" {
			if rt == 0 && d > 0 {
				per = "d1"
			} else {
				per = "m1"
			}
		}
		tBars = append(tBars, cta.Bar{
			Date: d, RawTime: rt, CloseTime: cta.BarCloseTime(per, d, rt),
			Open: float64(src[i].open), High: float64(src[i].high), Low: float64(src[i].low), Close: float64(src[i].close),
			Settle: float64(src[i].settle), Money: float64(src[i].money), Volume: float64(src[i].vol), Hold: float64(src[i].hold), Add: float64(src[i].add),
		})
	}
	tMu.Unlock()
}

//export goDtGetTicks
func goDtGetTicks(ticks *C.WT_WTSTickStruct, count C.uint32_t, isLast C.int) {
	_ = isLast
	if ticks == nil || count == 0 {
		return
	}
	src := unsafe.Slice(ticks, int(count))
	tMu.Lock()
	for i := range src {
		tk := cta.Tick{
			Exchg:         cFixed(&src[i].exchg[0], 16),
			Code:          cFixed(&src[i].code[0], 32),
			Price:         float64(src[i].price),
			Open:          float64(src[i].open),
			High:          float64(src[i].high),
			Low:           float64(src[i].low),
			SettlePrice:   float64(src[i].settle_price),
			UpperLimit:    float64(src[i].upper_limit),
			LowerLimit:    float64(src[i].lower_limit),
			TotalVolume:   float64(src[i].total_volume),
			Volume:        float64(src[i].volume),
			TotalTurnover: float64(src[i].total_turnover),
			TurnOver:      float64(src[i].turn_over),
			OpenInterest:  float64(src[i].open_interest),
			DiffInterest:  float64(src[i].diff_interest),
			TradingDate:   uint32(src[i].trading_date),
			ActionDate:    uint32(src[i].action_date),
			ActionTime:    uint32(src[i].action_time),
			PreClose:      float64(src[i].pre_close),
			PreSettle:     float64(src[i].pre_settle),
			PreInterest:   float64(src[i].pre_interest),
		}
		for j := 0; j < 10; j++ {
			tk.BidPrices[j], tk.AskPrices[j] = float64(src[i].bid_prices[j]), float64(src[i].ask_prices[j])
			tk.BidQty[j], tk.AskQty[j] = float64(src[i].bid_qty[j]), float64(src[i].ask_qty[j])
		}
		tTicks = append(tTicks, tk)
	}
	tMu.Unlock()
}

//export goDtGetOrdQue
func goDtGetOrdQue(items *C.WT_WTSOrdQueStruct, count C.uint32_t, isLast C.int) {
	_ = isLast
	if items == nil || count == 0 {
		return
	}
	src := unsafe.Slice(items, int(count))
	tMu.Lock()
	for i := range src {
		q := cta.OrdQue{
			Exchg: cFixed(&src[i].exchg[0], 16), Code: cFixed(&src[i].code[0], 32),
			TradingDate: uint32(src[i].trading_date), ActionDate: uint32(src[i].action_date), ActionTime: uint32(src[i].action_time),
			Side: uint32(src[i].side), Price: float64(src[i].price), OrderItems: uint32(src[i].order_items), QSize: uint32(src[i].qsize),
		}
		for j := 0; j < 50; j++ {
			q.Volumes[j] = uint32(src[i].volumes[j])
		}
		tOrdQue = append(tOrdQue, q)
	}
	tMu.Unlock()
}

//export goDtGetOrdDtl
func goDtGetOrdDtl(items *C.WT_WTSOrdDtlStruct, count C.uint32_t, isLast C.int) {
	_ = isLast
	if items == nil || count == 0 {
		return
	}
	src := unsafe.Slice(items, int(count))
	tMu.Lock()
	for i := range src {
		tOrdDtl = append(tOrdDtl, cta.OrdDtl{
			Exchg: cFixed(&src[i].exchg[0], 16), Code: cFixed(&src[i].code[0], 32),
			TradingDate: uint32(src[i].trading_date), ActionDate: uint32(src[i].action_date), ActionTime: uint32(src[i].action_time),
			Index: uint64(src[i].index), Price: float64(src[i].price), Volume: uint32(src[i].volume), Side: uint32(src[i].side), OType: uint32(src[i].otype),
		})
	}
	tMu.Unlock()
}

//export goDtGetTrans
func goDtGetTrans(items *C.WT_WTSTransStruct, count C.uint32_t, isLast C.int) {
	_ = isLast
	if items == nil || count == 0 {
		return
	}
	src := unsafe.Slice(items, int(count))
	tMu.Lock()
	for i := range src {
		tTrans = append(tTrans, cta.Trans{
			Exchg: cFixed(&src[i].exchg[0], 16), Code: cFixed(&src[i].code[0], 32),
			TradingDate: uint32(src[i].trading_date), ActionDate: uint32(src[i].action_date), ActionTime: uint32(src[i].action_time),
			Index: int64(src[i].index), TType: uint32(src[i].ttype), Side: uint32(src[i].side),
			Price: float64(src[i].price), Volume: uint32(src[i].volume), AskOrder: int64(src[i].askorder), BidOrder: int64(src[i].bidorder),
		})
	}
	tMu.Unlock()
}

//export goMqMessage
func goMqMessage(id C.uint32_t, topic *C.char, data *C.char, dataLen C.uint32_t) {
	var body string
	if data != nil && dataLen > 0 {
		body = string(unsafe.Slice((*byte)(unsafe.Pointer(data)), int(dataLen)))
	}
	tMu.Lock()
	tMQMsgs = append(tMQMsgs, MQMessage{ID: uint32(id), Topic: C.GoString(topic), Data: body})
	tMu.Unlock()
}

//export goDpParserEvt
func goDpParserEvt(evtId C.uint32_t, id *C.char) {
	_, _ = evtId, id
	dpMu.Lock()
	dpRes.ParserEvents++
	dpMu.Unlock()
}

//export goDpParserSub
func goDpParserSub(id *C.char, fullCode *C.char, isForSub C.int) {
	_ = id
	if isForSub != 0 && fullCode != nil {
		dpMu.Lock()
		dpRes.ParserSubs = append(dpRes.ParserSubs, C.GoString(fullCode))
		dpMu.Unlock()
	}
}

//export goDpDumpBars
func goDpDumpBars(id *C.char, stdCode *C.char, period *C.char, bars *C.WT_WTSBarStruct, count C.uint32_t) C.int {
	_, _, _, _ = id, stdCode, period, bars
	dpMu.Lock()
	dpRes.DumpedBars += int(count)
	dpMu.Unlock()
	return 1
}

//export goDpDumpTicks
func goDpDumpTicks(id *C.char, stdCode *C.char, uDate C.uint32_t, ticks *C.WT_WTSTickStruct, count C.uint32_t) C.int {
	_, _, _, _ = id, stdCode, uDate, ticks
	dpMu.Lock()
	dpRes.DumpedTicks += int(count)
	dpMu.Unlock()
	return 1
}

//export goTdAccount
func goTdAccount(isLast C.int) { _ = isLast; tdMu.Lock(); tdRes.Accounts++; tdMu.Unlock() }

//export goTdOrder
func goTdOrder(isLast C.int) { _ = isLast; tdMu.Lock(); tdRes.Orders++; tdMu.Unlock() }

//export goTdTrade
func goTdTrade(isLast C.int) { _ = isLast; tdMu.Lock(); tdRes.Trades++; tdMu.Unlock() }

//export goTdPosition
func goTdPosition(isLast C.int) { _ = isLast; tdMu.Lock(); tdRes.Positions++; tdMu.Unlock() }

func openDH(runtimeDir string) error {
	libName := LibFileName(runtime.GOOS, "WtDtHelper")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wtdh_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	return nil
}

func DtHelperReadDSBBars(runtimeDir, barFile string) ([]cta.Bar, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = ""
	tMu.Unlock()
	cf := C.CString(barFile)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dsb_bars(cf)
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDSBTicks(runtimeDir, tickFile string) ([]cta.Tick, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTicks = nil
	tMu.Unlock()
	cf := C.CString(tickFile)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dsb_ticks(cf)
	tMu.Lock()
	out := tTicks
	tTicks = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDMBBars(runtimeDir, barFile string) ([]cta.Bar, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = ""
	tMu.Unlock()
	cf := C.CString(barFile)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dmb_bars(cf)
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDMBTicks(runtimeDir, tickFile string) ([]cta.Tick, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTicks = nil
	tMu.Unlock()
	cf := C.CString(tickFile)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dmb_ticks(cf)
	tMu.Lock()
	out := tTicks
	tTicks = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDSBOrdQue(runtimeDir, f string) ([]cta.OrdQue, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tOrdQue = nil
	tMu.Unlock()
	cf := C.CString(f)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dsb_ordque(cf)
	tMu.Lock()
	out := tOrdQue
	tOrdQue = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDSBOrdDtl(runtimeDir, f string) ([]cta.OrdDtl, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tOrdDtl = nil
	tMu.Unlock()
	cf := C.CString(f)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dsb_orddtl(cf)
	tMu.Lock()
	out := tOrdDtl
	tOrdDtl = nil
	tMu.Unlock()
	return out, nil
}

func DtHelperReadDSBTrans(runtimeDir, f string) ([]cta.Trans, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTrans = nil
	tMu.Unlock()
	cf := C.CString(f)
	defer C.free(unsafe.Pointer(cf))
	_ = C.wtdh_read_dsb_trans(cf)
	tMu.Lock()
	out := tTrans
	tTrans = nil
	tMu.Unlock()
	return out, nil
}

func fillCTick(dst *C.WT_WTSTickStruct, t cta.Tick) {
	writeFixed(&dst.exchg[0], 16, t.Exchg)
	writeFixed(&dst.code[0], 32, t.Code)
	dst.price = C.double(t.Price)
	dst.open = C.double(t.Open)
	dst.high = C.double(t.High)
	dst.low = C.double(t.Low)
	dst.settle_price = C.double(t.SettlePrice)
	dst.upper_limit = C.double(t.UpperLimit)
	dst.lower_limit = C.double(t.LowerLimit)
	dst.total_volume = C.double(t.TotalVolume)
	dst.volume = C.double(t.Volume)
	dst.total_turnover = C.double(t.TotalTurnover)
	dst.turn_over = C.double(t.TurnOver)
	dst.open_interest = C.double(t.OpenInterest)
	dst.diff_interest = C.double(t.DiffInterest)
	dst.trading_date = C.uint32_t(t.TradingDate)
	dst.action_date = C.uint32_t(t.ActionDate)
	dst.action_time = C.uint32_t(t.ActionTime)
	dst.pre_close = C.double(t.PreClose)
	dst.pre_settle = C.double(t.PreSettle)
	dst.pre_interest = C.double(t.PreInterest)
	for j := 0; j < 10; j++ {
		dst.bid_prices[j] = C.double(t.BidPrices[j])
		dst.ask_prices[j] = C.double(t.AskPrices[j])
		dst.bid_qty[j] = C.double(t.BidQty[j])
		dst.ask_qty[j] = C.double(t.AskQty[j])
	}
}

func DtHelperStoreBars(runtimeDir, outFile string, bars []cta.Bar, period string) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	if len(bars) == 0 {
		return fmt.Errorf("empty bars")
	}
	sz := C.size_t(len(bars)) * C.size_t(unsafe.Sizeof(C.WT_WTSBarStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return fmt.Errorf("calloc failed for %d bars", len(bars))
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSBarStruct)(buf), len(bars))
	for i, b := range bars {
		dst[i].date = C.uint32_t(b.Date)
		dst[i].time = C.uint64_t(b.RawTime)
		dst[i].open, dst[i].high, dst[i].low, dst[i].close = C.double(b.Open), C.double(b.High), C.double(b.Low), C.double(b.Close)
		dst[i].settle, dst[i].money, dst[i].vol, dst[i].hold, dst[i].add = C.double(b.Settle), C.double(b.Money), C.double(b.Volume), C.double(b.Hold), C.double(b.Add)
	}
	cf, cp := C.CString(outFile), C.CString(period)
	defer C.free(unsafe.Pointer(cf))
	defer C.free(unsafe.Pointer(cp))
	if !bool(C.wtdh_store_bars(cf, (*C.WT_WTSBarStruct)(buf), C.int(len(bars)), cp)) {
		return fmt.Errorf("store_bars failed for %s", outFile)
	}
	return nil
}

func DtHelperStoreTicks(runtimeDir, outFile string, ticks []cta.Tick) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	if len(ticks) == 0 {
		return fmt.Errorf("empty ticks")
	}
	sz := C.size_t(len(ticks)) * C.size_t(unsafe.Sizeof(C.WT_WTSTickStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return fmt.Errorf("calloc failed for %d ticks", len(ticks))
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSTickStruct)(buf), len(ticks))
	for i, t := range ticks {
		fillCTick(&dst[i], t)
	}
	cf := C.CString(outFile)
	defer C.free(unsafe.Pointer(cf))
	if !bool(C.wtdh_store_ticks(cf, (*C.WT_WTSTickStruct)(buf), C.int(len(ticks)))) {
		return fmt.Errorf("store_ticks failed for %s", outFile)
	}
	return nil
}

func DtHelperStoreOrdQue(runtimeDir, outFile string, items []cta.OrdQue) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	if len(items) == 0 {
		return fmt.Errorf("empty order queues")
	}
	sz := C.size_t(len(items)) * C.size_t(unsafe.Sizeof(C.WT_WTSOrdQueStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return fmt.Errorf("calloc failed for %d order queues", len(items))
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSOrdQueStruct)(buf), len(items))
	for i, q := range items {
		writeFixed(&dst[i].exchg[0], 16, q.Exchg)
		writeFixed(&dst[i].code[0], 32, q.Code)
		dst[i].trading_date, dst[i].action_date, dst[i].action_time = C.uint32_t(q.TradingDate), C.uint32_t(q.ActionDate), C.uint32_t(q.ActionTime)
		dst[i].side, dst[i].price, dst[i].order_items, dst[i].qsize = C.uint32_t(q.Side), C.double(q.Price), C.uint32_t(q.OrderItems), C.uint32_t(q.QSize)
		for j := 0; j < 50; j++ {
			dst[i].volumes[j] = C.uint32_t(q.Volumes[j])
		}
	}
	cf := C.CString(outFile)
	defer C.free(unsafe.Pointer(cf))
	if !bool(C.wtdh_store_ordque(cf, (*C.WT_WTSOrdQueStruct)(buf), C.int(len(items)))) {
		return fmt.Errorf("store_order_queues failed for %s", outFile)
	}
	return nil
}

func DtHelperStoreOrdDtl(runtimeDir, outFile string, items []cta.OrdDtl) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	if len(items) == 0 {
		return fmt.Errorf("empty order details")
	}
	sz := C.size_t(len(items)) * C.size_t(unsafe.Sizeof(C.WT_WTSOrdDtlStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return fmt.Errorf("calloc failed for %d order details", len(items))
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSOrdDtlStruct)(buf), len(items))
	for i, d := range items {
		writeFixed(&dst[i].exchg[0], 16, d.Exchg)
		writeFixed(&dst[i].code[0], 32, d.Code)
		dst[i].trading_date, dst[i].action_date, dst[i].action_time = C.uint32_t(d.TradingDate), C.uint32_t(d.ActionDate), C.uint32_t(d.ActionTime)
		dst[i].index, dst[i].price, dst[i].volume, dst[i].side, dst[i].otype = C.uint64_t(d.Index), C.double(d.Price), C.uint32_t(d.Volume), C.uint32_t(d.Side), C.uint32_t(d.OType)
	}
	cf := C.CString(outFile)
	defer C.free(unsafe.Pointer(cf))
	if !bool(C.wtdh_store_orddtl(cf, (*C.WT_WTSOrdDtlStruct)(buf), C.int(len(items)))) {
		return fmt.Errorf("store_order_details failed for %s", outFile)
	}
	return nil
}

func DtHelperStoreTrans(runtimeDir, outFile string, items []cta.Trans) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	if len(items) == 0 {
		return fmt.Errorf("empty transactions")
	}
	sz := C.size_t(len(items)) * C.size_t(unsafe.Sizeof(C.WT_WTSTransStruct{}))
	buf := C.calloc(1, sz)
	if buf == nil {
		return fmt.Errorf("calloc failed for %d transactions", len(items))
	}
	defer C.free(buf)
	dst := unsafe.Slice((*C.WT_WTSTransStruct)(buf), len(items))
	for i, x := range items {
		writeFixed(&dst[i].exchg[0], 16, x.Exchg)
		writeFixed(&dst[i].code[0], 32, x.Code)
		dst[i].trading_date, dst[i].action_date, dst[i].action_time = C.uint32_t(x.TradingDate), C.uint32_t(x.ActionDate), C.uint32_t(x.ActionTime)
		dst[i].index, dst[i].ttype, dst[i].side = C.int64_t(x.Index), C.uint32_t(x.TType), C.uint32_t(x.Side)
		dst[i].price, dst[i].volume, dst[i].askorder, dst[i].bidorder = C.double(x.Price), C.uint32_t(x.Volume), C.int64_t(x.AskOrder), C.int64_t(x.BidOrder)
	}
	cf := C.CString(outFile)
	defer C.free(unsafe.Pointer(cf))
	if !bool(C.wtdh_store_trans(cf, (*C.WT_WTSTransStruct)(buf), C.int(len(items)))) {
		return fmt.Errorf("store_transactions failed for %s", outFile)
	}
	return nil
}

func DtHelperDumpBars(runtimeDir, binFolder, csvFolder, filter string) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	cb, cc, cf := C.CString(binFolder), C.CString(csvFolder), C.CString(filter)
	defer C.free(unsafe.Pointer(cb))
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cf))
	C.wtdh_dump_bars(cb, cc, cf)
	return nil
}

func DtHelperDumpTicks(runtimeDir, binFolder, csvFolder, filter string) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	cb, cc, cf := C.CString(binFolder), C.CString(csvFolder), C.CString(filter)
	defer C.free(unsafe.Pointer(cb))
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cf))
	C.wtdh_dump_ticks(cb, cc, cf)
	return nil
}

func DtHelperTransCSVBars(runtimeDir, csvFolder, binFolder, period string) error {
	if err := openDH(runtimeDir); err != nil {
		return err
	}
	cc, cb, cp := C.CString(csvFolder), C.CString(binFolder), C.CString(period)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cb))
	defer C.free(unsafe.Pointer(cp))
	C.wtdh_trans_csv_bars(cc, cb, cp)
	return nil
}

func DtHelperResampleBars(runtimeDir, barFile string, fromTime, endTime uint64, period string, times uint32, sessInfo string) ([]cta.Bar, error) {
	if err := openDH(runtimeDir); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = period
	tMu.Unlock()
	cf, cp, cs := C.CString(barFile), C.CString(period), C.CString(sessInfo)
	defer C.free(unsafe.Pointer(cf))
	defer C.free(unsafe.Pointer(cp))
	defer C.free(unsafe.Pointer(cs))
	_ = C.wtdh_resample_bars(cf, C.uint64_t(fromTime), C.uint64_t(endTime), cp, C.uint32_t(times), cs)
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func MsgQueRoundTrip(runtimeDir, url, topic, payload string) ([]MQMessage, error) {
	libName := LibFileName(runtime.GOOS, "WtMsgQue")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wtmq_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return nil, fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tMQMsgs = nil
	tMu.Unlock()

	curl, ctopic, cdata := C.CString(url), C.CString(topic), C.CString(payload)
	defer C.free(unsafe.Pointer(curl))
	defer C.free(unsafe.Pointer(ctopic))
	defer C.free(unsafe.Pointer(cdata))

	srv := C.wtmq_create_server(curl, C.bool(true))
	cli := C.wtmq_create_client(curl)
	C.wtmq_subscribe(cli, ctopic)
	C.wtmq_start_client(cli)
	time.Sleep(150 * time.Millisecond)
	C.wtmq_publish(srv, ctopic, cdata, C.uint32_t(len(payload)))
	time.Sleep(250 * time.Millisecond)
	C.wtmq_destroy_client(cli)
	C.wtmq_destroy_server(srv)

	tMu.Lock()
	out := append([]MQMessage(nil), tMQMsgs...)
	tMQMsgs = nil
	tMu.Unlock()
	return out, nil
}

func ensureSV(runtimeDir, cfgFile, logCfg string) error {
	libName := LibFileName(runtime.GOOS, "WtDtServo")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wtsv_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	svMu.Lock()
	defer svMu.Unlock()
	if cfgFile != "" && !svInited {
		cc, cl := C.CString(cfgFile), C.CString(logCfg)
		defer C.free(unsafe.Pointer(cc))
		defer C.free(unsafe.Pointer(cl))
		C.wtsv_init(cc, C.bool(true), cl)
		svInited = true
	}
	return nil
}

func DtServoVersion(runtimeDir string) (string, error) {
	if err := ensureSV(runtimeDir, "", ""); err != nil {
		return "", err
	}
	return C.GoString(C.wtsv_version()), nil
}

func DtServoGetBarsByCount(runtimeDir, cfgFile, logCfg, stdCode, period string, count uint32, endTime uint64) ([]cta.Bar, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = period
	tMu.Unlock()
	cs, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cs))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtsv_get_bars_by_count(cs, cp, C.uint32_t(count), C.uint64_t(endTime))
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func DtServoGetBarsByRange(runtimeDir, cfgFile, logCfg, stdCode, period string, beginTime, endTime uint64) ([]cta.Bar, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = period
	tMu.Unlock()
	cs, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cs))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtsv_get_bars_by_range(cs, cp, C.uint64_t(beginTime), C.uint64_t(endTime))
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func DtServoGetBarsByDate(runtimeDir, cfgFile, logCfg, stdCode, period string, uDate uint32) ([]cta.Bar, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tBars = nil
	tPeriod = period
	tMu.Unlock()
	cs, cp := C.CString(stdCode), C.CString(period)
	defer C.free(unsafe.Pointer(cs))
	defer C.free(unsafe.Pointer(cp))
	_ = C.wtsv_get_bars_by_date(cs, cp, C.uint32_t(uDate))
	tMu.Lock()
	out := tBars
	tBars = nil
	tMu.Unlock()
	return out, nil
}

func DtServoGetTicksByCount(runtimeDir, cfgFile, logCfg, stdCode string, count uint32, endTime uint64) ([]cta.Tick, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTicks = nil
	tMu.Unlock()
	cs := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cs))
	_ = C.wtsv_get_ticks_by_count(cs, C.uint32_t(count), C.uint64_t(endTime))
	tMu.Lock()
	out := tTicks
	tTicks = nil
	tMu.Unlock()
	return out, nil
}

func DtServoGetTicksByRange(runtimeDir, cfgFile, logCfg, stdCode string, beginTime, endTime uint64) ([]cta.Tick, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTicks = nil
	tMu.Unlock()
	cs := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cs))
	_ = C.wtsv_get_ticks_by_range(cs, C.uint64_t(beginTime), C.uint64_t(endTime))
	tMu.Lock()
	out := tTicks
	tTicks = nil
	tMu.Unlock()
	return out, nil
}

func DtServoGetTicksByDate(runtimeDir, cfgFile, logCfg, stdCode string, uDate uint32) ([]cta.Tick, error) {
	if err := ensureSV(runtimeDir, cfgFile, logCfg); err != nil {
		return nil, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tMu.Lock()
	tTicks = nil
	tMu.Unlock()
	cs := C.CString(stdCode)
	defer C.free(unsafe.Pointer(cs))
	_ = C.wtsv_get_ticks_by_date(cs, C.uint32_t(uDate))
	tMu.Lock()
	out := tTicks
	tTicks = nil
	tMu.Unlock()
	return out, nil
}

func DtServoClearCache(runtimeDir string) error {
	if err := ensureSV(runtimeDir, "", ""); err != nil {
		return err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	svMu.Lock()
	defer svMu.Unlock()
	C.wtsv_clear_cache()
	return nil
}

func openDP(runtimeDir string) error {
	libName := LibFileName(runtime.GOOS, "WtDtPorter")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wtdp_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	return nil
}

func DtPorterVersion(runtimeDir string) (string, error) {
	if err := openDP(runtimeDir); err != nil {
		return "", err
	}
	return C.GoString(C.wtdp_version()), nil
}

func DtPorterRunSmoke(runtimeDir, cfgFile, logCfg, parserID, dumperID string, ticks []cta.Tick) (DtPorterResult, error) {
	if err := openDP(runtimeDir); err != nil {
		return DtPorterResult{}, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	dpMu.Lock()
	dpRes = DtPorterResult{Version: C.GoString(C.wtdp_version())}
	dpMu.Unlock()

	cc, cl := C.CString(cfgFile), C.CString(logCfg)
	defer C.free(unsafe.Pointer(cc))
	defer C.free(unsafe.Pointer(cl))
	C.wtdp_register_parser_callbacks()
	C.wtdp_register_extended_dumper()
	C.wtdp_init(cc, cl, C.bool(true), C.bool(true))

	if parserID != "" {
		cp := C.CString(parserID)
		defer C.free(unsafe.Pointer(cp))
		if !bool(C.wtdp_create_ext_parser(cp)) {
			return DtPorterResult{}, fmt.Errorf("WtDtPorter create_ext_parser(%s) failed", parserID)
		}
	}
	if dumperID != "" {
		cd := C.CString(dumperID)
		defer C.free(unsafe.Pointer(cd))
		if !bool(C.wtdp_create_ext_dumper(cd)) {
			return DtPorterResult{}, fmt.Errorf("WtDtPorter create_ext_dumper(%s) failed", dumperID)
		}
	}
	C.wtdp_start(C.bool(true))
	if parserID != "" && len(ticks) > 0 {
		cp := C.CString(parserID)
		defer C.free(unsafe.Pointer(cp))
		for _, t := range ticks {
			var ct C.WT_WTSTickStruct
			fillCTick(&ct, t)
			C.wtdp_parser_push_quote(cp, &ct, C.uint32_t(1))
			dpMu.Lock()
			dpRes.PushedTicks++
			dpMu.Unlock()
		}
	}
	time.Sleep(200 * time.Millisecond)
	dpMu.Lock()
	out := dpRes
	dpMu.Unlock()
	return out, nil
}

func openEX(runtimeDir string) error {
	libName := LibFileName(runtime.GOOS, "WtExecMon")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wtex_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	return nil
}

func ExecMonVersion(runtimeDir string) (string, error) {
	if err := openEX(runtimeDir); err != nil {
		return "", err
	}
	return C.GoString(C.wtex_version()), nil
}

func ExecMonRun(runtimeDir, logCfg, cfgFile string, positions map[string]float64) (ExecMonResult, error) {
	if err := openEX(runtimeDir); err != nil {
		return ExecMonResult{}, err
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	absCfg, err := filepath.Abs(cfgFile)
	if err != nil {
		return ExecMonResult{}, fmt.Errorf("resolve exec config path %s: %w", cfgFile, err)
	}
	absLog := logCfg
	if strings.TrimSpace(logCfg) != "" {
		if filepath.IsAbs(logCfg) {
			absLog = logCfg
		} else if _, serr := os.Stat(logCfg); serr == nil {
			if al, aerr := filepath.Abs(logCfg); aerr == nil {
				absLog = al
			}
		} else {
			absLog = filepath.Join(filepath.Dir(absCfg), logCfg)
		}
	}
	cfgDir := filepath.Dir(absCfg)
	origWD, _ := os.Getwd()
	if cfgDir != "" {
		if err := os.Chdir(cfgDir); err != nil {
			return ExecMonResult{}, fmt.Errorf("chdir to exec config dir %s: %w", cfgDir, err)
		}
		defer func() {
			if origWD != "" {
				_ = os.Chdir(origWD)
			}
		}()
	}
	logArg := absLog
	logIsFile := true
	if cfgDir != "" && absLog != "" {
		if rel, rerr := filepath.Rel(cfgDir, absLog); rerr == nil && !strings.HasPrefix(rel, "..") {
			logArg = rel
		} else if data, rerr := os.ReadFile(absLog); rerr == nil {
			logArg = string(data)
			logIsFile = false
		}
	}
	cl, cc := C.CString(logArg), C.CString(absCfg)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(cc))
	C.wtex_init_exec(cl, C.bool(logIsFile))
	C.wtex_config_exec(cc, C.bool(true))
	C.wtex_run_exec()
	for code, qty := range positions {
		cs := C.CString(code)
		C.wtex_set_position(cs, C.double(qty))
		C.free(unsafe.Pointer(cs))
	}
	C.wtex_commit_positions()
	time.Sleep(150 * time.Millisecond)
	C.wtex_release_exec()
	return ExecMonResult{
		Version:   C.GoString(C.wtex_version()),
		Positions: len(positions),
		Committed: true,
	}, nil
}

func TraderDumperRun(runtimeDir, logCfg, cfgFile string, waitMs int) (TraderDumpResult, error) {
	libName := LibFileName(runtime.GOOS, "TraderDumper")
	p := C.CString(filepath.Join(runtimeDir, libName))
	defer C.free(unsafe.Pointer(p))
	errBuf := make([]byte, 512)
	if C.wttd_open(p, (*C.char)(unsafe.Pointer(&errBuf[0])), C.size_t(len(errBuf))) != 0 {
		return TraderDumpResult{}, fmt.Errorf("open %s: %s", libName, strings.TrimRight(string(errBuf), "\x00"))
	}
	tOpMu.Lock()
	defer tOpMu.Unlock()
	tdMu.Lock()
	tdRes = TraderDumpResult{}
	tdMu.Unlock()

	cl, cc := C.CString(logCfg), C.CString(cfgFile)
	defer C.free(unsafe.Pointer(cl))
	defer C.free(unsafe.Pointer(cc))
	C.wttd_register_callbacks()
	C.wttd_init(cl)
	if !bool(C.wttd_config(cc, C.bool(true))) {
		return TraderDumpResult{}, fmt.Errorf("TraderDumper config failed: %s", cfgFile)
	}
	C.wttd_run(C.bool(false))
	if waitMs <= 0 {
		waitMs = 500
	}
	time.Sleep(time.Duration(waitMs) * time.Millisecond)
	C.wttd_release()
	tdMu.Lock()
	out := tdRes
	tdMu.Unlock()
	return out, nil
}
