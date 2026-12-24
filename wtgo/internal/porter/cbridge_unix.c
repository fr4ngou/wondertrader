//go:build cgo && linux

#include "cbridge.h"

#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

/* Go callbacks exported by cbridge_cgo.go */
extern void goWTOnEvent(uint32_t evtId, uint32_t curDate, uint32_t curTime);
extern void goWTOnInit(uint64_t handle);
extern void goWTOnSessionEvent(uint64_t handle, uint32_t curTDate, int isBegin);
extern void goWTOnTick(uint64_t handle, char* stdCode, WT_WTSTickStruct* tick);
extern void goWTOnBar(uint64_t handle, char* stdCode, char* period, WT_WTSBarStruct* bar);
extern void goWTOnCalculate(uint64_t handle, uint32_t curDate, uint32_t curTime);
extern void goWTOnCondTrigger(uint64_t handle, char* stdCode, double target, double price, char* userTag);
extern void goWTOnGetBars(uint64_t handle, char* stdCode, char* period, WT_WTSBarStruct* bars, uint32_t count, int isLast);
extern void goWTOnGetTicks(uint64_t handle, char* stdCode, WT_WTSTickStruct* ticks, uint32_t count, int isLast);
extern void goWTOnGetPosition(uint64_t handle, char* stdCode, double position, int isLast);

extern void goWTOnOrdQue(uint64_t handle, char* stdCode, WT_WTSOrdQueStruct* ordQue);
extern void goWTOnGetOrdQue(uint64_t handle, char* stdCode, WT_WTSOrdQueStruct* ordQue, uint32_t count, int isLast);
extern void goWTOnOrdDtl(uint64_t handle, char* stdCode, WT_WTSOrdDtlStruct* ordDtl);
extern void goWTOnGetOrdDtl(uint64_t handle, char* stdCode, WT_WTSOrdDtlStruct* ordDtl, uint32_t count, int isLast);
extern void goWTOnTrans(uint64_t handle, char* stdCode, WT_WTSTransStruct* trans);
extern void goWTOnGetTrans(uint64_t handle, char* stdCode, WT_WTSTransStruct* trans, uint32_t count, int isLast);

extern void goWTOnHftChannel(uint64_t handle, char* trader, uint32_t evtId);
extern void goWTOnHftOrd(uint64_t handle, uint32_t localId, char* stdCode, int isBuy, double totalQty, double leftQty, double price, int isCanceled, char* userTag);
extern void goWTOnHftTrd(uint64_t handle, uint32_t localId, char* stdCode, int isBuy, double vol, double price, char* userTag);
extern void goWTOnHftEntrust(uint64_t handle, uint32_t localId, char* stdCode, int ok, char* message, char* userTag);
extern void goWTOnHftPos(uint64_t handle, char* stdCode, int isLong, double preVol, double preAvail, double newVol, double newAvail);

extern void goWTOnParserEvt(uint32_t evtId, char* id);
extern void goWTOnParserSub(char* id, char* fullCode, int isForSub);
extern void goWTOnExecInit(char* id);
extern void goWTOnExecCmd(char* id, char* stdCode, double targetPos);

extern int goWTOnLoadFnlBars(char* stdCode, char* period);
extern int goWTOnLoadRawBars(char* stdCode, char* period);
extern int goWTOnLoadAdjFactors(char* stdCode);
extern int goWTOnLoadRawTicks(char* stdCode, uint32_t uDate);

/* Common trampolines */
static void WT_PORTER_FLAG tramp_evt(uint32_t evtId, uint32_t curDate, uint32_t curTime) {
    goWTOnEvent(evtId, curDate, curTime);
}
static void WT_PORTER_FLAG tramp_init(wt_ctx_handler_t h) {
    goWTOnInit((uint64_t)h);
}
static void WT_PORTER_FLAG tramp_sess(wt_ctx_handler_t h, uint32_t curTDate, bool isBegin) {
    goWTOnSessionEvent((uint64_t)h, curTDate, isBegin ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_tick(wt_ctx_handler_t h, const char* stdCode, WT_WTSTickStruct* tick) {
    goWTOnTick((uint64_t)h, (char*)stdCode, tick);
}
static void WT_PORTER_FLAG tramp_bar(wt_ctx_handler_t h, const char* stdCode, const char* period, WT_WTSBarStruct* newBar) {
    goWTOnBar((uint64_t)h, (char*)stdCode, (char*)period, newBar);
}
static void WT_PORTER_FLAG tramp_calc(wt_ctx_handler_t h, uint32_t curDate, uint32_t curTime) {
    goWTOnCalculate((uint64_t)h, curDate, curTime);
}
static void WT_PORTER_FLAG tramp_cond(wt_ctx_handler_t h, const char* stdCode, double target, double price, const char* usertag) {
    goWTOnCondTrigger((uint64_t)h, (char*)stdCode, target, price, (char*)usertag);
}
static void WT_PORTER_FLAG tramp_get_bars(wt_ctx_handler_t h, const char* stdCode, const char* period, WT_WTSBarStruct* bar, uint32_t count, bool isLast) {
    goWTOnGetBars((uint64_t)h, (char*)stdCode, (char*)period, bar, count, isLast ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_get_ticks(wt_ctx_handler_t h, const char* stdCode, WT_WTSTickStruct* tick, uint32_t count, bool isLast) {
    goWTOnGetTicks((uint64_t)h, (char*)stdCode, tick, count, isLast ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_get_pos(wt_ctx_handler_t h, const char* stdCode, double position, bool isLast) {
    goWTOnGetPosition((uint64_t)h, (char*)stdCode, position, isLast ? 1 : 0);
}

static void WT_PORTER_FLAG tramp_ordque(wt_ctx_handler_t h, const char* stdCode, WT_WTSOrdQueStruct* q) {
    goWTOnOrdQue((uint64_t)h, (char*)stdCode, q);
}
static void WT_PORTER_FLAG tramp_get_ordque(wt_ctx_handler_t h, const char* stdCode, WT_WTSOrdQueStruct* q, uint32_t count, bool isLast) {
    goWTOnGetOrdQue((uint64_t)h, (char*)stdCode, q, count, isLast ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_orddtl(wt_ctx_handler_t h, const char* stdCode, WT_WTSOrdDtlStruct* d) {
    goWTOnOrdDtl((uint64_t)h, (char*)stdCode, d);
}
static void WT_PORTER_FLAG tramp_get_orddtl(wt_ctx_handler_t h, const char* stdCode, WT_WTSOrdDtlStruct* d, uint32_t count, bool isLast) {
    goWTOnGetOrdDtl((uint64_t)h, (char*)stdCode, d, count, isLast ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_trans(wt_ctx_handler_t h, const char* stdCode, WT_WTSTransStruct* t) {
    goWTOnTrans((uint64_t)h, (char*)stdCode, t);
}
static void WT_PORTER_FLAG tramp_get_trans(wt_ctx_handler_t h, const char* stdCode, WT_WTSTransStruct* t, uint32_t count, bool isLast) {
    goWTOnGetTrans((uint64_t)h, (char*)stdCode, t, count, isLast ? 1 : 0);
}

static void WT_PORTER_FLAG tramp_hft_chnl(wt_ctx_handler_t h, const char* trader, uint32_t evtid) {
    goWTOnHftChannel((uint64_t)h, (char*)trader, evtid);
}
static void WT_PORTER_FLAG tramp_hft_ord(wt_ctx_handler_t h, uint32_t localid, const char* stdCode, bool isBuy, double totalQty, double leftQty, double price, bool isCanceled, const char* userTag) {
    goWTOnHftOrd((uint64_t)h, localid, (char*)stdCode, isBuy ? 1 : 0, totalQty, leftQty, price, isCanceled ? 1 : 0, (char*)userTag);
}
static void WT_PORTER_FLAG tramp_hft_trd(wt_ctx_handler_t h, uint32_t localid, const char* stdCode, bool isBuy, double vol, double price, const char* userTag) {
    goWTOnHftTrd((uint64_t)h, localid, (char*)stdCode, isBuy ? 1 : 0, vol, price, (char*)userTag);
}
static void WT_PORTER_FLAG tramp_hft_entrust(wt_ctx_handler_t h, uint32_t localid, const char* stdCode, bool bSuccess, const char* message, const char* userTag) {
    goWTOnHftEntrust((uint64_t)h, localid, (char*)stdCode, bSuccess ? 1 : 0, (char*)message, (char*)userTag);
}
static void WT_PORTER_FLAG tramp_hft_pos(wt_ctx_handler_t h, const char* stdCode, bool isLong, double prevol, double preavail, double newvol, double newavail) {
    goWTOnHftPos((uint64_t)h, (char*)stdCode, isLong ? 1 : 0, prevol, preavail, newvol, newavail);
}

static void WT_PORTER_FLAG tramp_parser_evt(uint32_t evtId, const char* id) {
    goWTOnParserEvt(evtId, (char*)id);
}
static void WT_PORTER_FLAG tramp_parser_sub(const char* id, const char* fullCode, bool isForSub) {
    goWTOnParserSub((char*)id, (char*)fullCode, isForSub ? 1 : 0);
}
static void WT_PORTER_FLAG tramp_exec_init(const char* id) {
    goWTOnExecInit((char*)id);
}
static void WT_PORTER_FLAG tramp_exec_cmd(const char* id, const char* stdCode, double targetPos) {
    goWTOnExecCmd((char*)id, (char*)stdCode, targetPos);
}

static bool WT_PORTER_FLAG tramp_load_fnl_bars(const char* stdCode, const char* period) {
    return goWTOnLoadFnlBars((char*)stdCode, (char*)period) != 0;
}
static bool WT_PORTER_FLAG tramp_load_raw_bars(const char* stdCode, const char* period) {
    return goWTOnLoadRawBars((char*)stdCode, (char*)period) != 0;
}
static bool WT_PORTER_FLAG tramp_load_adj(const char* stdCode) {
    return goWTOnLoadAdjFactors((char*)stdCode) != 0;
}
static bool WT_PORTER_FLAG tramp_load_raw_ticks(const char* stdCode, uint32_t uDate) {
    return goWTOnLoadRawTicks((char*)stdCode, uDate) != 0;
}

static void write_err(char* errBuf, size_t errCap, const char* msg) {
    if (errBuf && errCap > 0) {
        snprintf(errBuf, errCap, "%s", msg ? msg : "unknown error");
    }
}

static int load_sym(void* h, const char* name, void** out, char* errBuf, size_t errCap) {
    dlerror();
    void* sym = dlsym(h, name);
    const char* err = dlerror();
    if (err != NULL || sym == NULL) {
        char tmp[256];
        snprintf(tmp, sizeof(tmp), "dlsym(%s) failed: %s", name, err ? err : "NULL");
        write_err(errBuf, errCap, tmp);
        return -1;
    }
    *out = sym;
    return 0;
}

static void load_sym_opt(void* h, const char* name, void** out) {
    dlerror();
    void* sym = dlsym(h, name);
    const char* err = dlerror();
    *out = (err == NULL) ? sym : NULL;
}

/* ==================== WtBtPorter (Backtest) ==================== */
typedef struct WtBtApi {
    void* handle;
    void             (WT_PORTER_FLAG *register_evt_callback)(wt_cb_event);
    void             (WT_PORTER_FLAG *register_cta_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_calc, wt_cb_stra_bar, wt_cb_session_evt, wt_cb_stra_calc, wt_cb_stra_cond_trigger);
    void             (WT_PORTER_FLAG *register_sel_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_calc, wt_cb_stra_bar, wt_cb_session_evt, wt_cb_stra_calc);
    void             (WT_PORTER_FLAG *register_hft_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_bar, wt_cb_hft_channel, wt_cb_hft_ord, wt_cb_hft_trd, wt_cb_hft_entrust, wt_cb_orddtl, wt_cb_ordque, wt_cb_trans, wt_cb_session_evt);
    void             (WT_PORTER_FLAG *register_ext_data_loader)(wt_cb_load_bars, wt_cb_load_bars, wt_cb_load_adj, wt_cb_load_ticks, bool);
    void             (WT_PORTER_FLAG *feed_raw_bars)(WT_WTSBarStruct*, uint32_t);
    void             (WT_PORTER_FLAG *feed_raw_ticks)(WT_WTSTickStruct*, uint32_t);
    void             (WT_PORTER_FLAG *init_backtest)(const char*, bool, const char*);
    void             (WT_PORTER_FLAG *config_backtest)(const char*, bool);
    void             (WT_PORTER_FLAG *set_time_range)(uint64_t, uint64_t);
    void             (WT_PORTER_FLAG *enable_tick)(bool);
    wt_ctx_handler_t (WT_PORTER_FLAG *init_cta_mocker)(const char*, int, bool, bool, bool, bool);
    wt_ctx_handler_t (WT_PORTER_FLAG *init_hft_mocker)(const char*, bool);
    wt_ctx_handler_t (WT_PORTER_FLAG *init_sel_mocker)(const char*, uint32_t, uint32_t, const char*, const char*, const char*, int, bool);
    void             (WT_PORTER_FLAG *run_backtest)(bool, bool);
    void             (WT_PORTER_FLAG *stop_backtest)(void);
    void             (WT_PORTER_FLAG *release_backtest)(void);
    const char*      (WT_PORTER_FLAG *get_version)(void);
    const char*      (WT_PORTER_FLAG *get_raw_stdcode)(const char*);

    /* CTA */
    uint32_t         (WT_PORTER_FLAG *cta_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, bool, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *cta_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    double           (WT_PORTER_FLAG *cta_get_position)(wt_ctx_handler_t, const char*, bool, const char*);
    void             (WT_PORTER_FLAG *cta_get_all_position)(wt_ctx_handler_t, wt_cb_get_position);
    double           (WT_PORTER_FLAG *cta_get_position_avgpx)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_position_profit)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_detail_entertime)(wt_ctx_handler_t, const char*, const char*);
    double           (WT_PORTER_FLAG *cta_get_detail_cost)(wt_ctx_handler_t, const char*, const char*);
    double           (WT_PORTER_FLAG *cta_get_detail_profit)(wt_ctx_handler_t, const char*, const char*, int);
    uint64_t         (WT_PORTER_FLAG *cta_get_first_entertime)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_last_entertime)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_last_exittime)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_last_enterprice)(wt_ctx_handler_t, const char*);
    const char*      (WT_PORTER_FLAG *cta_get_last_entertag)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_fund_data)(wt_ctx_handler_t, int);
    double           (WT_PORTER_FLAG *cta_get_price)(const char*);
    double           (WT_PORTER_FLAG *cta_get_day_price)(const char*, int);
    uint32_t         (WT_PORTER_FLAG *cta_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *cta_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *cta_get_tdate)(void);
    void             (WT_PORTER_FLAG *cta_set_position)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_enter_long)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_exit_long)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_enter_short)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_exit_short)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_sub_bar_events)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *cta_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    const char*      (WT_PORTER_FLAG *cta_load_userdata)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_set_chart_kline)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_add_chart_mark)(wt_ctx_handler_t, double, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_register_index)(wt_ctx_handler_t, const char*, uint32_t);
    bool             (WT_PORTER_FLAG *cta_register_index_line)(wt_ctx_handler_t, const char*, const char*, uint32_t);
    bool             (WT_PORTER_FLAG *cta_add_index_baseline)(wt_ctx_handler_t, const char*, const char*, double);
    bool             (WT_PORTER_FLAG *cta_set_index_value)(wt_ctx_handler_t, const char*, const char*, double);

    /* HFT */
    double           (WT_PORTER_FLAG *hft_get_position)(wt_ctx_handler_t, const char*, bool);
    double           (WT_PORTER_FLAG *hft_get_position_profit)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_position_avgpx)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_undone)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_price)(const char*);
    uint32_t         (WT_PORTER_FLAG *hft_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_secs)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *hft_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    uint32_t         (WT_PORTER_FLAG *hft_get_ordque)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ordque);
    uint32_t         (WT_PORTER_FLAG *hft_get_orddtl)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_orddtl);
    uint32_t         (WT_PORTER_FLAG *hft_get_trans)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_trans);
    void             (WT_PORTER_FLAG *hft_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_order_queue)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_order_detail)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_transaction)(wt_ctx_handler_t, const char*);
    bool             (WT_PORTER_FLAG *hft_cancel)(wt_ctx_handler_t, uint32_t);
    const char*      (WT_PORTER_FLAG *hft_cancel_all)(wt_ctx_handler_t, const char*, bool);
    const char*      (WT_PORTER_FLAG *hft_buy)(wt_ctx_handler_t, const char*, double, double, const char*, int);
    const char*      (WT_PORTER_FLAG *hft_sell)(wt_ctx_handler_t, const char*, double, double, const char*, int);
    void             (WT_PORTER_FLAG *hft_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    const char*      (WT_PORTER_FLAG *hft_load_userdata)(wt_ctx_handler_t, const char*, const char*);

    /* SEL */
    double           (WT_PORTER_FLAG *sel_get_position)(wt_ctx_handler_t, const char*, bool, const char*);
    void             (WT_PORTER_FLAG *sel_set_position)(wt_ctx_handler_t, const char*, double, const char*);
    void             (WT_PORTER_FLAG *sel_get_all_position)(wt_ctx_handler_t, wt_cb_get_position);
    double           (WT_PORTER_FLAG *sel_get_price)(const char*);
    double           (WT_PORTER_FLAG *sel_get_day_price)(const char*, int);
    double           (WT_PORTER_FLAG *sel_get_fund_data)(wt_ctx_handler_t, int);
    uint32_t         (WT_PORTER_FLAG *sel_get_tdate)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *sel_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    void             (WT_PORTER_FLAG *sel_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *sel_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    void             (WT_PORTER_FLAG *sel_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    const char*      (WT_PORTER_FLAG *sel_load_userdata)(wt_ctx_handler_t, const char*, const char*);
} WtBtApi;

static WtBtApi g_bt;

int wtbt_open(const char* path, char* errBuf, size_t errCap) {
    memset(&g_bt, 0, sizeof(g_bt));
    void* h = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        write_err(errBuf, errCap, dlerror());
        return -1;
    }
    g_bt.handle = h;

#define REQ(field) \
    if (load_sym(h, #field, (void**)&g_bt.field, errBuf, errCap) != 0) { \
        wtbt_close(); \
        return -1; \
    }
#define OPT(field) load_sym_opt(h, #field, (void**)&g_bt.field)

    REQ(register_evt_callback);
    REQ(register_cta_callbacks);
    REQ(register_sel_callbacks);
    REQ(register_hft_callbacks);
    REQ(register_ext_data_loader);
    REQ(feed_raw_bars);
    REQ(feed_raw_ticks);
    REQ(init_backtest);
    REQ(config_backtest);
    REQ(set_time_range);
    REQ(enable_tick);
    REQ(init_cta_mocker);
    REQ(init_hft_mocker);
    REQ(init_sel_mocker);
    REQ(run_backtest);
    OPT(stop_backtest);
    REQ(release_backtest);
    REQ(get_version);
    OPT(get_raw_stdcode);

    REQ(cta_get_bars);
    OPT(cta_get_ticks);
    REQ(cta_get_position);
    REQ(cta_get_all_position);
    OPT(cta_get_position_avgpx);
    OPT(cta_get_position_profit);
    OPT(cta_get_detail_entertime);
    OPT(cta_get_detail_cost);
    OPT(cta_get_detail_profit);
    OPT(cta_get_first_entertime);
    OPT(cta_get_last_entertime);
    OPT(cta_get_last_exittime);
    OPT(cta_get_last_enterprice);
    OPT(cta_get_last_entertag);
    OPT(cta_get_fund_data);
    REQ(cta_get_price);
    OPT(cta_get_day_price);
    REQ(cta_get_date);
    REQ(cta_get_time);
    REQ(cta_get_tdate);
    REQ(cta_set_position);
    OPT(cta_enter_long);
    OPT(cta_exit_long);
    OPT(cta_enter_short);
    OPT(cta_exit_short);
    REQ(cta_sub_bar_events);
    REQ(cta_sub_ticks);
    REQ(cta_log_text);
    REQ(cta_load_userdata);
    REQ(cta_save_userdata);
    OPT(cta_set_chart_kline);
    OPT(cta_add_chart_mark);
    OPT(cta_register_index);
    OPT(cta_register_index_line);
    OPT(cta_add_index_baseline);
    OPT(cta_set_index_value);

    OPT(hft_get_position);
    OPT(hft_get_position_profit);
    OPT(hft_get_position_avgpx);
    OPT(hft_get_undone);
    OPT(hft_get_price);
    OPT(hft_get_date);
    OPT(hft_get_time);
    OPT(hft_get_secs);
    OPT(hft_get_bars);
    OPT(hft_get_ticks);
    OPT(hft_get_ordque);
    OPT(hft_get_orddtl);
    OPT(hft_get_trans);
    OPT(hft_log_text);
    OPT(hft_sub_ticks);
    OPT(hft_sub_order_queue);
    OPT(hft_sub_order_detail);
    OPT(hft_sub_transaction);
    OPT(hft_cancel);
    OPT(hft_cancel_all);
    OPT(hft_buy);
    OPT(hft_sell);
    OPT(hft_save_userdata);
    OPT(hft_load_userdata);

    OPT(sel_get_position);
    OPT(sel_set_position);
    OPT(sel_get_all_position);
    OPT(sel_get_price);
    OPT(sel_get_day_price);
    OPT(sel_get_fund_data);
    OPT(sel_get_tdate);
    OPT(sel_get_date);
    OPT(sel_get_time);
    OPT(sel_get_bars);
    OPT(sel_get_ticks);
    OPT(sel_sub_ticks);
    OPT(sel_log_text);
    OPT(sel_save_userdata);
    OPT(sel_load_userdata);

#undef REQ
#undef OPT
    return 0;
}

void wtbt_close(void) {
    /* One-run-per-process policy: avoid dlclose of WT libs whose static destructors may race,
     * and keep function pointers intact so any late C++ thread cannot observe zeroed slots. */
    g_bt.handle = NULL;
}

const char* wtbt_get_version(void) { return g_bt.get_version ? g_bt.get_version() : ""; }
const char* wtbt_get_raw_stdcode(const char* stdCode) { return g_bt.get_raw_stdcode ? g_bt.get_raw_stdcode(stdCode) : stdCode; }

void wtbt_register_callbacks(void) {
    if (g_bt.register_evt_callback) g_bt.register_evt_callback(tramp_evt);
    if (g_bt.register_cta_callbacks) g_bt.register_cta_callbacks(tramp_init, tramp_tick, tramp_calc, tramp_bar, tramp_sess, NULL, tramp_cond);
}
void wtbt_register_hft_callbacks(void) {
    if (g_bt.register_evt_callback) g_bt.register_evt_callback(tramp_evt);
    if (g_bt.register_hft_callbacks) g_bt.register_hft_callbacks(tramp_init, tramp_tick, tramp_bar, tramp_hft_chnl, tramp_hft_ord, tramp_hft_trd, tramp_hft_entrust, tramp_orddtl, tramp_ordque, tramp_trans, tramp_sess);
}
void wtbt_register_sel_callbacks(void) {
    if (g_bt.register_evt_callback) g_bt.register_evt_callback(tramp_evt);
    if (g_bt.register_sel_callbacks) g_bt.register_sel_callbacks(tramp_init, tramp_tick, tramp_calc, tramp_bar, tramp_sess, NULL);
}
void wtbt_register_ext_data_loader(bool autoTrans) {
    if (g_bt.register_ext_data_loader) g_bt.register_ext_data_loader(tramp_load_fnl_bars, tramp_load_raw_bars, tramp_load_adj, tramp_load_raw_ticks, autoTrans);
}
void wtbt_feed_raw_bars(WT_WTSBarStruct* bars, uint32_t count) {
    if (g_bt.feed_raw_bars) g_bt.feed_raw_bars(bars, count);
}
void wtbt_feed_raw_ticks(WT_WTSTickStruct* ticks, uint32_t count) {
    if (g_bt.feed_raw_ticks) g_bt.feed_raw_ticks(ticks, count);
}
void wtbt_init_backtest(const char* logProfile, bool isFile, const char* outDir) {
    if (g_bt.init_backtest) g_bt.init_backtest(logProfile, isFile, outDir);
}
void wtbt_config_backtest(const char* cfgFile, bool isFile) {
    if (g_bt.config_backtest) g_bt.config_backtest(cfgFile, isFile);
}
void wtbt_set_time_range(uint64_t stime, uint64_t etime) {
    if (g_bt.set_time_range) g_bt.set_time_range(stime, etime);
}
void wtbt_enable_tick(bool enabled) {
    if (g_bt.enable_tick) g_bt.enable_tick(enabled);
}
uint64_t wtbt_init_cta_mocker(const char* name, int slippage, bool hook, bool persistData, bool incremental, bool ratioSlp) {
    return g_bt.init_cta_mocker ? (uint64_t)g_bt.init_cta_mocker(name, slippage, hook, persistData, incremental, ratioSlp) : 0;
}
uint64_t wtbt_init_hft_mocker(const char* name, bool hook) {
    return g_bt.init_hft_mocker ? (uint64_t)g_bt.init_hft_mocker(name, hook) : 0;
}
uint64_t wtbt_init_sel_mocker(const char* name, uint32_t date, uint32_t time, const char* period, const char* trdtpl, const char* session, int slippage, bool ratioSlp) {
    return g_bt.init_sel_mocker ? (uint64_t)g_bt.init_sel_mocker(name, date, time, period, trdtpl, session, slippage, ratioSlp) : 0;
}
void wtbt_run_backtest(bool needDump, bool async) {
    if (g_bt.run_backtest) g_bt.run_backtest(needDump, async);
}
void wtbt_stop_backtest(void) {
    if (g_bt.stop_backtest) g_bt.stop_backtest();
}
void wtbt_release_backtest(void) {
    if (g_bt.release_backtest) g_bt.release_backtest();
}

/* Backtest CTA */
uint32_t wtbt_cta_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt, bool isMain) {
    return g_bt.cta_get_bars ? g_bt.cta_get_bars((wt_ctx_handler_t)h, code, period, cnt, isMain, tramp_get_bars) : 0;
}
uint32_t wtbt_cta_get_ticks(uint64_t h, const char* code, uint32_t cnt) {
    return g_bt.cta_get_ticks ? g_bt.cta_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0;
}
double wtbt_cta_get_position(uint64_t h, const char* code, bool onlyValid, const char* openTag) {
    return g_bt.cta_get_position ? g_bt.cta_get_position((wt_ctx_handler_t)h, code, onlyValid, openTag) : 0.0;
}
void wtbt_cta_get_all_position(uint64_t h) {
    if (g_bt.cta_get_all_position) g_bt.cta_get_all_position((wt_ctx_handler_t)h, tramp_get_pos);
}
double wtbt_cta_get_position_avgpx(uint64_t h, const char* code) { return g_bt.cta_get_position_avgpx ? g_bt.cta_get_position_avgpx((wt_ctx_handler_t)h, code) : 0.0; }
double wtbt_cta_get_position_profit(uint64_t h, const char* code) { return g_bt.cta_get_position_profit ? g_bt.cta_get_position_profit((wt_ctx_handler_t)h, code) : 0.0; }
uint64_t wtbt_cta_get_detail_entertime(uint64_t h, const char* code, const char* tag) { return g_bt.cta_get_detail_entertime ? g_bt.cta_get_detail_entertime((wt_ctx_handler_t)h, code, tag) : 0; }
double wtbt_cta_get_detail_cost(uint64_t h, const char* code, const char* tag) { return g_bt.cta_get_detail_cost ? g_bt.cta_get_detail_cost((wt_ctx_handler_t)h, code, tag) : 0.0; }
double wtbt_cta_get_detail_profit(uint64_t h, const char* code, const char* tag, int flag) { return g_bt.cta_get_detail_profit ? g_bt.cta_get_detail_profit((wt_ctx_handler_t)h, code, tag, flag) : 0.0; }
uint64_t wtbt_cta_get_first_entertime(uint64_t h, const char* code) { return g_bt.cta_get_first_entertime ? g_bt.cta_get_first_entertime((wt_ctx_handler_t)h, code) : 0; }
uint64_t wtbt_cta_get_last_entertime(uint64_t h, const char* code) { return g_bt.cta_get_last_entertime ? g_bt.cta_get_last_entertime((wt_ctx_handler_t)h, code) : 0; }
uint64_t wtbt_cta_get_last_exittime(uint64_t h, const char* code) { return g_bt.cta_get_last_exittime ? g_bt.cta_get_last_exittime((wt_ctx_handler_t)h, code) : 0; }
double wtbt_cta_get_last_enterprice(uint64_t h, const char* code) { return g_bt.cta_get_last_enterprice ? g_bt.cta_get_last_enterprice((wt_ctx_handler_t)h, code) : 0.0; }
const char* wtbt_cta_get_last_entertag(uint64_t h, const char* code) { return g_bt.cta_get_last_entertag ? g_bt.cta_get_last_entertag((wt_ctx_handler_t)h, code) : ""; }
double wtbt_cta_get_fund_data(uint64_t h, int flag) { return g_bt.cta_get_fund_data ? g_bt.cta_get_fund_data((wt_ctx_handler_t)h, flag) : 0.0; }
double wtbt_cta_get_price(const char* code) { return g_bt.cta_get_price ? g_bt.cta_get_price(code) : 0.0; }
double wtbt_cta_get_day_price(const char* code, int flag) { return g_bt.cta_get_day_price ? g_bt.cta_get_day_price(code, flag) : 0.0; }
uint32_t wtbt_cta_get_date(void) { return g_bt.cta_get_date ? g_bt.cta_get_date() : 0; }
uint32_t wtbt_cta_get_time(void) { return g_bt.cta_get_time ? g_bt.cta_get_time() : 0; }
uint32_t wtbt_cta_get_tdate(void) { return g_bt.cta_get_tdate ? g_bt.cta_get_tdate() : 0; }
void wtbt_cta_set_position(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_bt.cta_set_position) g_bt.cta_set_position((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtbt_cta_enter_long(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_bt.cta_enter_long) g_bt.cta_enter_long((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtbt_cta_exit_long(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_bt.cta_exit_long) g_bt.cta_exit_long((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtbt_cta_enter_short(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_bt.cta_enter_short) g_bt.cta_enter_short((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtbt_cta_exit_short(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_bt.cta_exit_short) g_bt.cta_exit_short((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtbt_cta_sub_bar_events(uint64_t h, const char* code, const char* period) { if (g_bt.cta_sub_bar_events) g_bt.cta_sub_bar_events((wt_ctx_handler_t)h, code, period); }
void wtbt_cta_sub_ticks(uint64_t h, const char* code) { if (g_bt.cta_sub_ticks) g_bt.cta_sub_ticks((wt_ctx_handler_t)h, code); }
void wtbt_cta_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_bt.cta_log_text) g_bt.cta_log_text((wt_ctx_handler_t)h, level, msg); }
const char* wtbt_cta_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_bt.cta_load_userdata ? g_bt.cta_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }
void wtbt_cta_save_userdata(uint64_t h, const char* key, const char* val) { if (g_bt.cta_save_userdata) g_bt.cta_save_userdata((wt_ctx_handler_t)h, key, val); }
void wtbt_cta_set_chart_kline(uint64_t h, const char* code, const char* period) { if (g_bt.cta_set_chart_kline) g_bt.cta_set_chart_kline((wt_ctx_handler_t)h, code, period); }
void wtbt_cta_add_chart_mark(uint64_t h, double price, const char* icon, const char* tag) { if (g_bt.cta_add_chart_mark) g_bt.cta_add_chart_mark((wt_ctx_handler_t)h, price, icon, tag); }
void wtbt_cta_register_index(uint64_t h, const char* idxName, uint32_t indexType) { if (g_bt.cta_register_index) g_bt.cta_register_index((wt_ctx_handler_t)h, idxName, indexType); }
bool wtbt_cta_register_index_line(uint64_t h, const char* idxName, const char* lineName, uint32_t lineType) { return g_bt.cta_register_index_line ? g_bt.cta_register_index_line((wt_ctx_handler_t)h, idxName, lineName, lineType) : false; }
bool wtbt_cta_add_index_baseline(uint64_t h, const char* idxName, const char* lineName, double val) { return g_bt.cta_add_index_baseline ? g_bt.cta_add_index_baseline((wt_ctx_handler_t)h, idxName, lineName, val) : false; }
bool wtbt_cta_set_index_value(uint64_t h, const char* idxName, const char* lineName, double val) { return g_bt.cta_set_index_value ? g_bt.cta_set_index_value((wt_ctx_handler_t)h, idxName, lineName, val) : false; }

/* Backtest HFT */
double wtbt_hft_get_position(uint64_t h, const char* code, bool onlyValid) { return g_bt.hft_get_position ? g_bt.hft_get_position((wt_ctx_handler_t)h, code, onlyValid) : 0.0; }
double wtbt_hft_get_position_profit(uint64_t h, const char* code) { return g_bt.hft_get_position_profit ? g_bt.hft_get_position_profit((wt_ctx_handler_t)h, code) : 0.0; }
double wtbt_hft_get_position_avgpx(uint64_t h, const char* code) { return g_bt.hft_get_position_avgpx ? g_bt.hft_get_position_avgpx((wt_ctx_handler_t)h, code) : 0.0; }
double wtbt_hft_get_undone(uint64_t h, const char* code) { return g_bt.hft_get_undone ? g_bt.hft_get_undone((wt_ctx_handler_t)h, code) : 0.0; }
double wtbt_hft_get_price(const char* code) { return g_bt.hft_get_price ? g_bt.hft_get_price(code) : 0.0; }
uint32_t wtbt_hft_get_date(void) { return g_bt.hft_get_date ? g_bt.hft_get_date() : 0; }
uint32_t wtbt_hft_get_time(void) { return g_bt.hft_get_time ? g_bt.hft_get_time() : 0; }
uint32_t wtbt_hft_get_secs(void) { return g_bt.hft_get_secs ? g_bt.hft_get_secs() : 0; }
uint32_t wtbt_hft_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt) { return g_bt.hft_get_bars ? g_bt.hft_get_bars((wt_ctx_handler_t)h, code, period, cnt, tramp_get_bars) : 0; }
uint32_t wtbt_hft_get_ticks(uint64_t h, const char* code, uint32_t cnt) { return g_bt.hft_get_ticks ? g_bt.hft_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0; }
uint32_t wtbt_hft_get_ordque(uint64_t h, const char* code, uint32_t cnt) { return g_bt.hft_get_ordque ? g_bt.hft_get_ordque((wt_ctx_handler_t)h, code, cnt, tramp_get_ordque) : 0; }
uint32_t wtbt_hft_get_orddtl(uint64_t h, const char* code, uint32_t cnt) { return g_bt.hft_get_orddtl ? g_bt.hft_get_orddtl((wt_ctx_handler_t)h, code, cnt, tramp_get_orddtl) : 0; }
uint32_t wtbt_hft_get_trans(uint64_t h, const char* code, uint32_t cnt) { return g_bt.hft_get_trans ? g_bt.hft_get_trans((wt_ctx_handler_t)h, code, cnt, tramp_get_trans) : 0; }
void wtbt_hft_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_bt.hft_log_text) g_bt.hft_log_text((wt_ctx_handler_t)h, level, msg); }
void wtbt_hft_sub_ticks(uint64_t h, const char* code) { if (g_bt.hft_sub_ticks) g_bt.hft_sub_ticks((wt_ctx_handler_t)h, code); }
void wtbt_hft_sub_ordque(uint64_t h, const char* code) { if (g_bt.hft_sub_order_queue) g_bt.hft_sub_order_queue((wt_ctx_handler_t)h, code); }
void wtbt_hft_sub_orddtl(uint64_t h, const char* code) { if (g_bt.hft_sub_order_detail) g_bt.hft_sub_order_detail((wt_ctx_handler_t)h, code); }
void wtbt_hft_sub_trans(uint64_t h, const char* code) { if (g_bt.hft_sub_transaction) g_bt.hft_sub_transaction((wt_ctx_handler_t)h, code); }
bool wtbt_hft_cancel(uint64_t h, uint32_t localid) { return g_bt.hft_cancel ? g_bt.hft_cancel((wt_ctx_handler_t)h, localid) : false; }
const char* wtbt_hft_cancel_all(uint64_t h, const char* code, bool isBuy) { return g_bt.hft_cancel_all ? g_bt.hft_cancel_all((wt_ctx_handler_t)h, code, isBuy) : ""; }
const char* wtbt_hft_buy(uint64_t h, const char* code, double price, double qty, const char* tag, int flag) { return g_bt.hft_buy ? g_bt.hft_buy((wt_ctx_handler_t)h, code, price, qty, tag, flag) : ""; }
const char* wtbt_hft_sell(uint64_t h, const char* code, double price, double qty, const char* tag, int flag) { return g_bt.hft_sell ? g_bt.hft_sell((wt_ctx_handler_t)h, code, price, qty, tag, flag) : ""; }
void wtbt_hft_save_userdata(uint64_t h, const char* key, const char* val) { if (g_bt.hft_save_userdata) g_bt.hft_save_userdata((wt_ctx_handler_t)h, key, val); }
const char* wtbt_hft_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_bt.hft_load_userdata ? g_bt.hft_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }

/* Backtest SEL */
double wtbt_sel_get_position(uint64_t h, const char* code, bool onlyValid, const char* tag) { return g_bt.sel_get_position ? g_bt.sel_get_position((wt_ctx_handler_t)h, code, onlyValid, tag) : 0.0; }
void wtbt_sel_set_position(uint64_t h, const char* code, double qty, const char* tag) { if (g_bt.sel_set_position) g_bt.sel_set_position((wt_ctx_handler_t)h, code, qty, tag); }
void wtbt_sel_get_all_position(uint64_t h) { if (g_bt.sel_get_all_position) g_bt.sel_get_all_position((wt_ctx_handler_t)h, tramp_get_pos); }
double wtbt_sel_get_price(const char* code) { return g_bt.sel_get_price ? g_bt.sel_get_price(code) : 0.0; }
double wtbt_sel_get_day_price(const char* code, int flag) { return g_bt.sel_get_day_price ? g_bt.sel_get_day_price(code, flag) : 0.0; }
double wtbt_sel_get_fund_data(uint64_t h, int flag) { return g_bt.sel_get_fund_data ? g_bt.sel_get_fund_data((wt_ctx_handler_t)h, flag) : 0.0; }
uint32_t wtbt_sel_get_tdate(void) { return g_bt.sel_get_tdate ? g_bt.sel_get_tdate() : 0; }
uint32_t wtbt_sel_get_date(void) { return g_bt.sel_get_date ? g_bt.sel_get_date() : 0; }
uint32_t wtbt_sel_get_time(void) { return g_bt.sel_get_time ? g_bt.sel_get_time() : 0; }
uint32_t wtbt_sel_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt) { return g_bt.sel_get_bars ? g_bt.sel_get_bars((wt_ctx_handler_t)h, code, period, cnt, tramp_get_bars) : 0; }
uint32_t wtbt_sel_get_ticks(uint64_t h, const char* code, uint32_t cnt) { return g_bt.sel_get_ticks ? g_bt.sel_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0; }
void wtbt_sel_sub_ticks(uint64_t h, const char* code) { if (g_bt.sel_sub_ticks) g_bt.sel_sub_ticks((wt_ctx_handler_t)h, code); }
void wtbt_sel_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_bt.sel_log_text) g_bt.sel_log_text((wt_ctx_handler_t)h, level, msg); }
void wtbt_sel_save_userdata(uint64_t h, const char* key, const char* val) { if (g_bt.sel_save_userdata) g_bt.sel_save_userdata((wt_ctx_handler_t)h, key, val); }
const char* wtbt_sel_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_bt.sel_load_userdata ? g_bt.sel_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }

/* ==================== WtPorter (Online) ==================== */
typedef struct WtRtApi {
    void* handle;
    void             (WT_PORTER_FLAG *register_evt_callback)(wt_cb_event);
    void             (WT_PORTER_FLAG *register_cta_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_calc, wt_cb_stra_bar, wt_cb_session_evt, wt_cb_stra_cond_trigger);
    void             (WT_PORTER_FLAG *register_sel_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_calc, wt_cb_stra_bar, wt_cb_session_evt);
    void             (WT_PORTER_FLAG *register_hft_callbacks)(wt_cb_stra_init, wt_cb_stra_tick, wt_cb_stra_bar, wt_cb_hft_channel, wt_cb_hft_ord, wt_cb_hft_trd, wt_cb_hft_entrust, wt_cb_orddtl, wt_cb_ordque, wt_cb_trans, wt_cb_session_evt, wt_cb_hft_pos);
    void             (WT_PORTER_FLAG *register_parser_callbacks)(wt_cb_parser_evt, wt_cb_parser_sub);
    void             (WT_PORTER_FLAG *register_exec_callbacks)(wt_cb_exec_init, wt_cb_exec_cmd);
    void             (WT_PORTER_FLAG *init_porter)(const char*, bool, const char*);
    void             (WT_PORTER_FLAG *config_porter)(const char*, bool);
    void             (WT_PORTER_FLAG *run_porter)(bool);
    void             (WT_PORTER_FLAG *release_porter)(void);
    const char*      (WT_PORTER_FLAG *get_version)(void);
    const char*      (WT_PORTER_FLAG *get_raw_stdcode)(const char*);
    bool             (WT_PORTER_FLAG *create_ext_parser)(const char*);
    bool             (WT_PORTER_FLAG *create_ext_executer)(const char*);
    void             (WT_PORTER_FLAG *parser_push_quote)(const char*, WT_WTSTickStruct*, uint32_t);
    wt_ctx_handler_t (WT_PORTER_FLAG *create_cta_context)(const char*, int);
    wt_ctx_handler_t (WT_PORTER_FLAG *create_sel_context)(const char*, uint32_t, uint32_t, const char*, const char*, const char*, int);
    wt_ctx_handler_t (WT_PORTER_FLAG *create_hft_context)(const char*, const char*, bool, int);

    /* CTA */
    uint32_t         (WT_PORTER_FLAG *cta_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, bool, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *cta_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    double           (WT_PORTER_FLAG *cta_get_position)(wt_ctx_handler_t, const char*, bool, const char*);
    void             (WT_PORTER_FLAG *cta_get_all_position)(wt_ctx_handler_t, wt_cb_get_position);
    double           (WT_PORTER_FLAG *cta_get_position_avgpx)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_position_profit)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_detail_entertime)(wt_ctx_handler_t, const char*, const char*);
    double           (WT_PORTER_FLAG *cta_get_detail_cost)(wt_ctx_handler_t, const char*, const char*);
    double           (WT_PORTER_FLAG *cta_get_detail_profit)(wt_ctx_handler_t, const char*, const char*, int);
    uint64_t         (WT_PORTER_FLAG *cta_get_first_entertime)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_last_entertime)(wt_ctx_handler_t, const char*);
    uint64_t         (WT_PORTER_FLAG *cta_get_last_exittime)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_last_enterprice)(wt_ctx_handler_t, const char*);
    const char*      (WT_PORTER_FLAG *cta_get_last_entertag)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *cta_get_fund_data)(wt_ctx_handler_t, int);
    double           (WT_PORTER_FLAG *cta_get_price)(const char*);
    double           (WT_PORTER_FLAG *cta_get_day_price)(const char*, int);
    uint32_t         (WT_PORTER_FLAG *cta_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *cta_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *cta_get_tdate)(void);
    void             (WT_PORTER_FLAG *cta_set_position)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_enter_long)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_exit_long)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_enter_short)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_exit_short)(wt_ctx_handler_t, const char*, double, const char*, double, double);
    void             (WT_PORTER_FLAG *cta_sub_bar_events)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *cta_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    const char*      (WT_PORTER_FLAG *cta_load_userdata)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_set_chart_kline)(wt_ctx_handler_t, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_add_chart_mark)(wt_ctx_handler_t, double, const char*, const char*);
    void             (WT_PORTER_FLAG *cta_register_index)(wt_ctx_handler_t, const char*, uint32_t);
    bool             (WT_PORTER_FLAG *cta_register_index_line)(wt_ctx_handler_t, const char*, const char*, uint32_t);
    bool             (WT_PORTER_FLAG *cta_add_index_baseline)(wt_ctx_handler_t, const char*, const char*, double);
    bool             (WT_PORTER_FLAG *cta_set_index_value)(wt_ctx_handler_t, const char*, const char*, double);

    /* HFT */
    double           (WT_PORTER_FLAG *hft_get_position)(wt_ctx_handler_t, const char*, bool);
    double           (WT_PORTER_FLAG *hft_get_position_profit)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_position_avgpx)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_undone)(wt_ctx_handler_t, const char*);
    double           (WT_PORTER_FLAG *hft_get_price)(const char*);
    uint32_t         (WT_PORTER_FLAG *hft_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_secs)(void);
    uint32_t         (WT_PORTER_FLAG *hft_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *hft_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    uint32_t         (WT_PORTER_FLAG *hft_get_ordque)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ordque);
    uint32_t         (WT_PORTER_FLAG *hft_get_orddtl)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_orddtl);
    uint32_t         (WT_PORTER_FLAG *hft_get_trans)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_trans);
    void             (WT_PORTER_FLAG *hft_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_order_queue)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_order_detail)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *hft_sub_transaction)(wt_ctx_handler_t, const char*);
    bool             (WT_PORTER_FLAG *hft_cancel)(wt_ctx_handler_t, uint32_t);
    const char*      (WT_PORTER_FLAG *hft_cancel_all)(wt_ctx_handler_t, const char*, bool);
    const char*      (WT_PORTER_FLAG *hft_buy)(wt_ctx_handler_t, const char*, double, double, const char*, int);
    const char*      (WT_PORTER_FLAG *hft_sell)(wt_ctx_handler_t, const char*, double, double, const char*, int);
    void             (WT_PORTER_FLAG *hft_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    const char*      (WT_PORTER_FLAG *hft_load_userdata)(wt_ctx_handler_t, const char*, const char*);

    /* SEL */
    double           (WT_PORTER_FLAG *sel_get_position)(wt_ctx_handler_t, const char*, bool, const char*);
    void             (WT_PORTER_FLAG *sel_set_position)(wt_ctx_handler_t, const char*, double, const char*);
    void             (WT_PORTER_FLAG *sel_get_all_position)(wt_ctx_handler_t, wt_cb_get_position);
    double           (WT_PORTER_FLAG *sel_get_price)(const char*);
    double           (WT_PORTER_FLAG *sel_get_day_price)(const char*, int);
    double           (WT_PORTER_FLAG *sel_get_fund_data)(wt_ctx_handler_t, int);
    uint32_t         (WT_PORTER_FLAG *sel_get_tdate)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_date)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_time)(void);
    uint32_t         (WT_PORTER_FLAG *sel_get_bars)(wt_ctx_handler_t, const char*, const char*, uint32_t, wt_cb_get_bars);
    uint32_t         (WT_PORTER_FLAG *sel_get_ticks)(wt_ctx_handler_t, const char*, uint32_t, wt_cb_get_ticks);
    void             (WT_PORTER_FLAG *sel_sub_ticks)(wt_ctx_handler_t, const char*);
    void             (WT_PORTER_FLAG *sel_log_text)(wt_ctx_handler_t, uint32_t, const char*);
    void             (WT_PORTER_FLAG *sel_save_userdata)(wt_ctx_handler_t, const char*, const char*);
    const char*      (WT_PORTER_FLAG *sel_load_userdata)(wt_ctx_handler_t, const char*, const char*);
} WtRtApi;

static WtRtApi g_rt;

int wtrt_open(const char* path, char* errBuf, size_t errCap) {
    memset(&g_rt, 0, sizeof(g_rt));
    void* h = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (!h) {
        write_err(errBuf, errCap, dlerror());
        return -1;
    }
    g_rt.handle = h;

#define REQ(field) \
    if (load_sym(h, #field, (void**)&g_rt.field, errBuf, errCap) != 0) { \
        wtrt_close(); \
        return -1; \
    }
#define OPT(field) load_sym_opt(h, #field, (void**)&g_rt.field)

    REQ(register_evt_callback);
    REQ(register_cta_callbacks);
    REQ(register_sel_callbacks);
    REQ(register_hft_callbacks);
    REQ(register_parser_callbacks);
    REQ(register_exec_callbacks);
    REQ(init_porter);
    REQ(config_porter);
    REQ(run_porter);
    REQ(release_porter);
    REQ(get_version);
    OPT(get_raw_stdcode);
    REQ(create_ext_parser);
    REQ(create_ext_executer);
    REQ(parser_push_quote);
    REQ(create_cta_context);
    REQ(create_sel_context);
    REQ(create_hft_context);

    REQ(cta_get_bars);
    OPT(cta_get_ticks);
    REQ(cta_get_position);
    REQ(cta_get_all_position);
    OPT(cta_get_position_avgpx);
    OPT(cta_get_position_profit);
    OPT(cta_get_detail_entertime);
    OPT(cta_get_detail_cost);
    OPT(cta_get_detail_profit);
    OPT(cta_get_first_entertime);
    OPT(cta_get_last_entertime);
    OPT(cta_get_last_exittime);
    OPT(cta_get_last_enterprice);
    OPT(cta_get_last_entertag);
    OPT(cta_get_fund_data);
    REQ(cta_get_price);
    OPT(cta_get_day_price);
    REQ(cta_get_date);
    REQ(cta_get_time);
    REQ(cta_get_tdate);
    REQ(cta_set_position);
    OPT(cta_enter_long);
    OPT(cta_exit_long);
    OPT(cta_enter_short);
    OPT(cta_exit_short);
    REQ(cta_sub_bar_events);
    REQ(cta_sub_ticks);
    REQ(cta_log_text);
    REQ(cta_load_userdata);
    REQ(cta_save_userdata);
    OPT(cta_set_chart_kline);
    OPT(cta_add_chart_mark);
    OPT(cta_register_index);
    OPT(cta_register_index_line);
    OPT(cta_add_index_baseline);
    OPT(cta_set_index_value);

    OPT(hft_get_position);
    OPT(hft_get_position_profit);
    OPT(hft_get_position_avgpx);
    OPT(hft_get_undone);
    OPT(hft_get_price);
    OPT(hft_get_date);
    OPT(hft_get_time);
    OPT(hft_get_secs);
    OPT(hft_get_bars);
    OPT(hft_get_ticks);
    OPT(hft_get_ordque);
    OPT(hft_get_orddtl);
    OPT(hft_get_trans);
    OPT(hft_log_text);
    OPT(hft_sub_ticks);
    OPT(hft_sub_order_queue);
    OPT(hft_sub_order_detail);
    OPT(hft_sub_transaction);
    OPT(hft_cancel);
    OPT(hft_cancel_all);
    OPT(hft_buy);
    OPT(hft_sell);
    OPT(hft_save_userdata);
    OPT(hft_load_userdata);

    OPT(sel_get_position);
    OPT(sel_set_position);
    OPT(sel_get_all_position);
    OPT(sel_get_price);
    OPT(sel_get_day_price);
    OPT(sel_get_fund_data);
    OPT(sel_get_tdate);
    OPT(sel_get_date);
    OPT(sel_get_time);
    OPT(sel_get_bars);
    OPT(sel_get_ticks);
    OPT(sel_sub_ticks);
    OPT(sel_log_text);
    OPT(sel_save_userdata);
    OPT(sel_load_userdata);

#undef REQ
#undef OPT
    return 0;
}

void wtrt_close(void) {
    /* Do not memset(&g_rt, 0, ...) while WtPorter background threads may still be alive. */
    g_rt.handle = NULL;
}

const char* wtrt_get_version(void) { return g_rt.get_version ? g_rt.get_version() : ""; }
const char* wtrt_get_raw_stdcode(const char* stdCode) { return g_rt.get_raw_stdcode ? g_rt.get_raw_stdcode(stdCode) : stdCode; }

void wtrt_register_cta_callbacks(void) {
    if (g_rt.register_evt_callback) g_rt.register_evt_callback(tramp_evt);
    if (g_rt.register_cta_callbacks) g_rt.register_cta_callbacks(tramp_init, tramp_tick, tramp_calc, tramp_bar, tramp_sess, tramp_cond);
}
void wtrt_register_sel_callbacks(void) {
    if (g_rt.register_evt_callback) g_rt.register_evt_callback(tramp_evt);
    if (g_rt.register_sel_callbacks) g_rt.register_sel_callbacks(tramp_init, tramp_tick, tramp_calc, tramp_bar, tramp_sess);
}
void wtrt_register_hft_callbacks(void) {
    if (g_rt.register_evt_callback) g_rt.register_evt_callback(tramp_evt);
    if (g_rt.register_hft_callbacks) g_rt.register_hft_callbacks(tramp_init, tramp_tick, tramp_bar, tramp_hft_chnl, tramp_hft_ord, tramp_hft_trd, tramp_hft_entrust, tramp_orddtl, tramp_ordque, tramp_trans, tramp_sess, tramp_hft_pos);
}
void wtrt_register_parser_callbacks(void) {
    if (g_rt.register_parser_callbacks) g_rt.register_parser_callbacks(tramp_parser_evt, tramp_parser_sub);
}
void wtrt_register_exec_callbacks(void) {
    if (g_rt.register_exec_callbacks) g_rt.register_exec_callbacks(tramp_exec_init, tramp_exec_cmd);
}
void wtrt_init_porter(const char* logCfg, bool isFile, const char* genDir) {
    if (g_rt.init_porter) g_rt.init_porter(logCfg, isFile, genDir);
}
void wtrt_config_porter(const char* cfgFile, bool isFile) {
    if (g_rt.config_porter) g_rt.config_porter(cfgFile, isFile);
}
void wtrt_run_porter(bool async) {
    if (g_rt.run_porter) g_rt.run_porter(async);
}
void wtrt_release_porter(void) {
    if (g_rt.release_porter) g_rt.release_porter();
}
bool wtrt_create_ext_parser(const char* id) {
    return g_rt.create_ext_parser ? g_rt.create_ext_parser(id) : false;
}
bool wtrt_create_ext_executer(const char* id) {
    return g_rt.create_ext_executer ? g_rt.create_ext_executer(id) : false;
}
void wtrt_parser_push_quote(const char* id, WT_WTSTickStruct* curTick, uint32_t procFlag) {
    if (g_rt.parser_push_quote) g_rt.parser_push_quote(id, curTick, procFlag);
}
uint64_t wtrt_create_cta_context(const char* name, int slippage) {
    return g_rt.create_cta_context ? (uint64_t)g_rt.create_cta_context(name, slippage) : 0;
}
uint64_t wtrt_create_sel_context(const char* name, uint32_t date, uint32_t time, const char* period, const char* trdtpl, const char* session, int slippage) {
    return g_rt.create_sel_context ? (uint64_t)g_rt.create_sel_context(name, date, time, period, trdtpl, session, slippage) : 0;
}
uint64_t wtrt_create_hft_context(const char* name, const char* trader, bool agent, int slippage) {
    return g_rt.create_hft_context ? (uint64_t)g_rt.create_hft_context(name, trader, agent, slippage) : 0;
}

/* Online CTA */
uint32_t wtrt_cta_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt, bool isMain) { return g_rt.cta_get_bars ? g_rt.cta_get_bars((wt_ctx_handler_t)h, code, period, cnt, isMain, tramp_get_bars) : 0; }
uint32_t wtrt_cta_get_ticks(uint64_t h, const char* code, uint32_t cnt) { return g_rt.cta_get_ticks ? g_rt.cta_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0; }
double wtrt_cta_get_position(uint64_t h, const char* code, bool onlyValid, const char* openTag) { return g_rt.cta_get_position ? g_rt.cta_get_position((wt_ctx_handler_t)h, code, onlyValid, openTag) : 0.0; }
void wtrt_cta_get_all_position(uint64_t h) { if (g_rt.cta_get_all_position) g_rt.cta_get_all_position((wt_ctx_handler_t)h, tramp_get_pos); }
double wtrt_cta_get_position_avgpx(uint64_t h, const char* code) { return g_rt.cta_get_position_avgpx ? g_rt.cta_get_position_avgpx((wt_ctx_handler_t)h, code) : 0.0; }
double wtrt_cta_get_position_profit(uint64_t h, const char* code) { return g_rt.cta_get_position_profit ? g_rt.cta_get_position_profit((wt_ctx_handler_t)h, code) : 0.0; }
uint64_t wtrt_cta_get_detail_entertime(uint64_t h, const char* code, const char* tag) { return g_rt.cta_get_detail_entertime ? g_rt.cta_get_detail_entertime((wt_ctx_handler_t)h, code, tag) : 0; }
double wtrt_cta_get_detail_cost(uint64_t h, const char* code, const char* tag) { return g_rt.cta_get_detail_cost ? g_rt.cta_get_detail_cost((wt_ctx_handler_t)h, code, tag) : 0.0; }
double wtrt_cta_get_detail_profit(uint64_t h, const char* code, const char* tag, int flag) { return g_rt.cta_get_detail_profit ? g_rt.cta_get_detail_profit((wt_ctx_handler_t)h, code, tag, flag) : 0.0; }
uint64_t wtrt_cta_get_first_entertime(uint64_t h, const char* code) { return g_rt.cta_get_first_entertime ? g_rt.cta_get_first_entertime((wt_ctx_handler_t)h, code) : 0; }
uint64_t wtrt_cta_get_last_entertime(uint64_t h, const char* code) { return g_rt.cta_get_last_entertime ? g_rt.cta_get_last_entertime((wt_ctx_handler_t)h, code) : 0; }
uint64_t wtrt_cta_get_last_exittime(uint64_t h, const char* code) { return g_rt.cta_get_last_exittime ? g_rt.cta_get_last_exittime((wt_ctx_handler_t)h, code) : 0; }
double wtrt_cta_get_last_enterprice(uint64_t h, const char* code) { return g_rt.cta_get_last_enterprice ? g_rt.cta_get_last_enterprice((wt_ctx_handler_t)h, code) : 0.0; }
const char* wtrt_cta_get_last_entertag(uint64_t h, const char* code) { return g_rt.cta_get_last_entertag ? g_rt.cta_get_last_entertag((wt_ctx_handler_t)h, code) : ""; }
double wtrt_cta_get_fund_data(uint64_t h, int flag) { return g_rt.cta_get_fund_data ? g_rt.cta_get_fund_data((wt_ctx_handler_t)h, flag) : 0.0; }
double wtrt_cta_get_price(const char* code) { return g_rt.cta_get_price ? g_rt.cta_get_price(code) : 0.0; }
double wtrt_cta_get_day_price(const char* code, int flag) { return g_rt.cta_get_day_price ? g_rt.cta_get_day_price(code, flag) : 0.0; }
uint32_t wtrt_cta_get_date(void) { return g_rt.cta_get_date ? g_rt.cta_get_date() : 0; }
uint32_t wtrt_cta_get_time(void) { return g_rt.cta_get_time ? g_rt.cta_get_time() : 0; }
uint32_t wtrt_cta_get_tdate(void) { return g_rt.cta_get_tdate ? g_rt.cta_get_tdate() : 0; }
void wtrt_cta_set_position(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_rt.cta_set_position) g_rt.cta_set_position((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtrt_cta_enter_long(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_rt.cta_enter_long) g_rt.cta_enter_long((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtrt_cta_exit_long(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_rt.cta_exit_long) g_rt.cta_exit_long((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtrt_cta_enter_short(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_rt.cta_enter_short) g_rt.cta_enter_short((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtrt_cta_exit_short(uint64_t h, const char* code, double qty, const char* tag, double lp, double sp) { if (g_rt.cta_exit_short) g_rt.cta_exit_short((wt_ctx_handler_t)h, code, qty, tag, lp, sp); }
void wtrt_cta_sub_bar_events(uint64_t h, const char* code, const char* period) { if (g_rt.cta_sub_bar_events) g_rt.cta_sub_bar_events((wt_ctx_handler_t)h, code, period); }
void wtrt_cta_sub_ticks(uint64_t h, const char* code) { if (g_rt.cta_sub_ticks) g_rt.cta_sub_ticks((wt_ctx_handler_t)h, code); }
void wtrt_cta_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_rt.cta_log_text) g_rt.cta_log_text((wt_ctx_handler_t)h, level, msg); }
const char* wtrt_cta_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_rt.cta_load_userdata ? g_rt.cta_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }
void wtrt_cta_save_userdata(uint64_t h, const char* key, const char* val) { if (g_rt.cta_save_userdata) g_rt.cta_save_userdata((wt_ctx_handler_t)h, key, val); }
void wtrt_cta_set_chart_kline(uint64_t h, const char* code, const char* period) { if (g_rt.cta_set_chart_kline) g_rt.cta_set_chart_kline((wt_ctx_handler_t)h, code, period); }
void wtrt_cta_add_chart_mark(uint64_t h, double price, const char* icon, const char* tag) { if (g_rt.cta_add_chart_mark) g_rt.cta_add_chart_mark((wt_ctx_handler_t)h, price, icon, tag); }
void wtrt_cta_register_index(uint64_t h, const char* idxName, uint32_t indexType) { if (g_rt.cta_register_index) g_rt.cta_register_index((wt_ctx_handler_t)h, idxName, indexType); }
bool wtrt_cta_register_index_line(uint64_t h, const char* idxName, const char* lineName, uint32_t lineType) { return g_rt.cta_register_index_line ? g_rt.cta_register_index_line((wt_ctx_handler_t)h, idxName, lineName, lineType) : false; }
bool wtrt_cta_add_index_baseline(uint64_t h, const char* idxName, const char* lineName, double val) { return g_rt.cta_add_index_baseline ? g_rt.cta_add_index_baseline((wt_ctx_handler_t)h, idxName, lineName, val) : false; }
bool wtrt_cta_set_index_value(uint64_t h, const char* idxName, const char* lineName, double val) { return g_rt.cta_set_index_value ? g_rt.cta_set_index_value((wt_ctx_handler_t)h, idxName, lineName, val) : false; }

/* Online HFT */
double wtrt_hft_get_position(uint64_t h, const char* code, bool onlyValid) { return g_rt.hft_get_position ? g_rt.hft_get_position((wt_ctx_handler_t)h, code, onlyValid) : 0.0; }
double wtrt_hft_get_position_profit(uint64_t h, const char* code) { return g_rt.hft_get_position_profit ? g_rt.hft_get_position_profit((wt_ctx_handler_t)h, code) : 0.0; }
double wtrt_hft_get_position_avgpx(uint64_t h, const char* code) { return g_rt.hft_get_position_avgpx ? g_rt.hft_get_position_avgpx((wt_ctx_handler_t)h, code) : 0.0; }
double wtrt_hft_get_undone(uint64_t h, const char* code) { return g_rt.hft_get_undone ? g_rt.hft_get_undone((wt_ctx_handler_t)h, code) : 0.0; }
double wtrt_hft_get_price(const char* code) { return g_rt.hft_get_price ? g_rt.hft_get_price(code) : 0.0; }
uint32_t wtrt_hft_get_date(void) { return g_rt.hft_get_date ? g_rt.hft_get_date() : 0; }
uint32_t wtrt_hft_get_time(void) { return g_rt.hft_get_time ? g_rt.hft_get_time() : 0; }
uint32_t wtrt_hft_get_secs(void) { return g_rt.hft_get_secs ? g_rt.hft_get_secs() : 0; }
uint32_t wtrt_hft_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt) { return g_rt.hft_get_bars ? g_rt.hft_get_bars((wt_ctx_handler_t)h, code, period, cnt, tramp_get_bars) : 0; }
uint32_t wtrt_hft_get_ticks(uint64_t h, const char* code, uint32_t cnt) { return g_rt.hft_get_ticks ? g_rt.hft_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0; }
uint32_t wtrt_hft_get_ordque(uint64_t h, const char* code, uint32_t cnt) { return g_rt.hft_get_ordque ? g_rt.hft_get_ordque((wt_ctx_handler_t)h, code, cnt, tramp_get_ordque) : 0; }
uint32_t wtrt_hft_get_orddtl(uint64_t h, const char* code, uint32_t cnt) { return g_rt.hft_get_orddtl ? g_rt.hft_get_orddtl((wt_ctx_handler_t)h, code, cnt, tramp_get_orddtl) : 0; }
uint32_t wtrt_hft_get_trans(uint64_t h, const char* code, uint32_t cnt) { return g_rt.hft_get_trans ? g_rt.hft_get_trans((wt_ctx_handler_t)h, code, cnt, tramp_get_trans) : 0; }
void wtrt_hft_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_rt.hft_log_text) g_rt.hft_log_text((wt_ctx_handler_t)h, level, msg); }
void wtrt_hft_sub_ticks(uint64_t h, const char* code) { if (g_rt.hft_sub_ticks) g_rt.hft_sub_ticks((wt_ctx_handler_t)h, code); }
void wtrt_hft_sub_ordque(uint64_t h, const char* code) { if (g_rt.hft_sub_order_queue) g_rt.hft_sub_order_queue((wt_ctx_handler_t)h, code); }
void wtrt_hft_sub_orddtl(uint64_t h, const char* code) { if (g_rt.hft_sub_order_detail) g_rt.hft_sub_order_detail((wt_ctx_handler_t)h, code); }
void wtrt_hft_sub_trans(uint64_t h, const char* code) { if (g_rt.hft_sub_transaction) g_rt.hft_sub_transaction((wt_ctx_handler_t)h, code); }
bool wtrt_hft_cancel(uint64_t h, uint32_t localid) { return g_rt.hft_cancel ? g_rt.hft_cancel((wt_ctx_handler_t)h, localid) : false; }
const char* wtrt_hft_cancel_all(uint64_t h, const char* code, bool isBuy) { return g_rt.hft_cancel_all ? g_rt.hft_cancel_all((wt_ctx_handler_t)h, code, isBuy) : ""; }
const char* wtrt_hft_buy(uint64_t h, const char* code, double price, double qty, const char* tag, int flag) { return g_rt.hft_buy ? g_rt.hft_buy((wt_ctx_handler_t)h, code, price, qty, tag, flag) : ""; }
const char* wtrt_hft_sell(uint64_t h, const char* code, double price, double qty, const char* tag, int flag) { return g_rt.hft_sell ? g_rt.hft_sell((wt_ctx_handler_t)h, code, price, qty, tag, flag) : ""; }
void wtrt_hft_save_userdata(uint64_t h, const char* key, const char* val) { if (g_rt.hft_save_userdata) g_rt.hft_save_userdata((wt_ctx_handler_t)h, key, val); }
const char* wtrt_hft_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_rt.hft_load_userdata ? g_rt.hft_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }

/* Online SEL */
double wtrt_sel_get_position(uint64_t h, const char* code, bool onlyValid, const char* tag) { return g_rt.sel_get_position ? g_rt.sel_get_position((wt_ctx_handler_t)h, code, onlyValid, tag) : 0.0; }
void wtrt_sel_set_position(uint64_t h, const char* code, double qty, const char* tag) { if (g_rt.sel_set_position) g_rt.sel_set_position((wt_ctx_handler_t)h, code, qty, tag); }
void wtrt_sel_get_all_position(uint64_t h) { if (g_rt.sel_get_all_position) g_rt.sel_get_all_position((wt_ctx_handler_t)h, tramp_get_pos); }
double wtrt_sel_get_price(const char* code) { return g_rt.sel_get_price ? g_rt.sel_get_price(code) : 0.0; }
double wtrt_sel_get_day_price(const char* code, int flag) { return g_rt.sel_get_day_price ? g_rt.sel_get_day_price(code, flag) : 0.0; }
double wtrt_sel_get_fund_data(uint64_t h, int flag) { return g_rt.sel_get_fund_data ? g_rt.sel_get_fund_data((wt_ctx_handler_t)h, flag) : 0.0; }
uint32_t wtrt_sel_get_tdate(void) { return g_rt.sel_get_tdate ? g_rt.sel_get_tdate() : 0; }
uint32_t wtrt_sel_get_date(void) { return g_rt.sel_get_date ? g_rt.sel_get_date() : 0; }
uint32_t wtrt_sel_get_time(void) { return g_rt.sel_get_time ? g_rt.sel_get_time() : 0; }
uint32_t wtrt_sel_get_bars(uint64_t h, const char* code, const char* period, uint32_t cnt) { return g_rt.sel_get_bars ? g_rt.sel_get_bars((wt_ctx_handler_t)h, code, period, cnt, tramp_get_bars) : 0; }
uint32_t wtrt_sel_get_ticks(uint64_t h, const char* code, uint32_t cnt) { return g_rt.sel_get_ticks ? g_rt.sel_get_ticks((wt_ctx_handler_t)h, code, cnt, tramp_get_ticks) : 0; }
void wtrt_sel_sub_ticks(uint64_t h, const char* code) { if (g_rt.sel_sub_ticks) g_rt.sel_sub_ticks((wt_ctx_handler_t)h, code); }
void wtrt_sel_log_text(uint64_t h, uint32_t level, const char* msg) { if (g_rt.sel_log_text) g_rt.sel_log_text((wt_ctx_handler_t)h, level, msg); }
void wtrt_sel_save_userdata(uint64_t h, const char* key, const char* val) { if (g_rt.sel_save_userdata) g_rt.sel_save_userdata((wt_ctx_handler_t)h, key, val); }
const char* wtrt_sel_load_userdata(uint64_t h, const char* key, const char* defVal) { return g_rt.sel_load_userdata ? g_rt.sel_load_userdata((wt_ctx_handler_t)h, key, defVal) : defVal; }

size_t wtbt_bar_struct_size(void) { return sizeof(WT_WTSBarStruct); }
size_t wtbt_tick_struct_size(void) { return sizeof(WT_WTSTickStruct); }
size_t wtbt_trans_struct_size(void) { return sizeof(WT_WTSTransStruct); }
size_t wtbt_orddtl_struct_size(void) { return sizeof(WT_WTSOrdDtlStruct); }
size_t wtbt_ordque_struct_size(void) { return sizeof(WT_WTSOrdQueStruct); }
size_t wtbt_ctx_handler_size(void) { return sizeof(wt_ctx_handler_t); }
