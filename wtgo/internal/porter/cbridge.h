#ifndef WT_GO_CBRIDGE_H
#define WT_GO_CBRIDGE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef _MSC_VER
#define WT_PORTER_FLAG __cdecl
#else
#define WT_PORTER_FLAG
#endif

/* Match typedef unsigned long CtxHandler in PorterDefs.h (Win64: 32-bit, Linux x86_64: 64-bit). */
typedef unsigned long wt_ctx_handler_t;

#pragma pack(push, 8)

typedef struct WT_WTSBarStruct {
    uint32_t date;
    uint32_t reserve_;
    uint64_t time;
    double   open;
    double   high;
    double   low;
    double   close;
    double   settle;
    double   money;
    double   vol;
    double   hold;
    double   add;
} WT_WTSBarStruct;

typedef struct WT_WTSTickStruct {
    char     exchg[16];
    char     code[32];
    double   price;
    double   open;
    double   high;
    double   low;
    double   settle_price;
    double   upper_limit;
    double   lower_limit;
    double   total_volume;
    double   volume;
    double   total_turnover;
    double   turn_over;
    double   open_interest;
    double   diff_interest;
    uint32_t trading_date;
    uint32_t action_date;
    uint32_t action_time;
    uint32_t reserve_;
    double   pre_close;
    double   pre_settle;
    double   pre_interest;
    double   bid_prices[10];
    double   ask_prices[10];
    double   bid_qty[10];
    double   ask_qty[10];
} WT_WTSTickStruct;

typedef struct WT_WTSOrdQueStruct {
    char     exchg[16];
    char     code[32];
    uint32_t trading_date;
    uint32_t action_date;
    uint32_t action_time;
    uint32_t side;
    double   price;
    uint32_t order_items;
    uint32_t qsize;
    uint32_t volumes[50];
} WT_WTSOrdQueStruct;

typedef struct WT_WTSOrdDtlStruct {
    char     exchg[16];
    char     code[32];
    uint32_t trading_date;
    uint32_t action_date;
    uint32_t action_time;
    uint32_t pad_;
    uint64_t index;
    double   price;
    uint32_t volume;
    uint32_t side;
    uint32_t otype;
    uint32_t pad2_;
} WT_WTSOrdDtlStruct;

typedef struct WT_WTSTransStruct {
    char     exchg[16];
    char     code[32];
    uint32_t trading_date;
    uint32_t action_date;
    uint32_t action_time;
    uint32_t pad_;
    int64_t  index;
    uint32_t ttype;
    uint32_t side;
    double   price;
    uint32_t volume;
    uint32_t pad2_;
    int64_t  askorder;
    int64_t  bidorder;
} WT_WTSTransStruct;

#pragma pack(pop)

/* Compile-time ABI 12 assertions matching WtAbiProbe output */
_Static_assert(sizeof(WT_WTSBarStruct) == 88, "WTSBarStruct size must be 88");
_Static_assert(offsetof(WT_WTSBarStruct, time) == 8, "WTSBarStruct.time offset must be 8");
_Static_assert(offsetof(WT_WTSBarStruct, open) == 16, "WTSBarStruct.open offset must be 16");
_Static_assert(offsetof(WT_WTSBarStruct, vol) == 64, "WTSBarStruct.vol offset must be 64");
_Static_assert(offsetof(WT_WTSBarStruct, add) == 80, "WTSBarStruct.add offset must be 80");

_Static_assert(sizeof(WT_WTSTickStruct) == 512, "WTSTickStruct size must be 512");
_Static_assert(offsetof(WT_WTSTickStruct, price) == 48, "WTSTickStruct.price offset must be 48");
_Static_assert(offsetof(WT_WTSTickStruct, trading_date) == 152, "WTSTickStruct.trading_date offset must be 152");
_Static_assert(offsetof(WT_WTSTickStruct, action_time) == 160, "WTSTickStruct.action_time offset must be 160");
_Static_assert(offsetof(WT_WTSTickStruct, bid_prices) == 192, "WTSTickStruct.bid_prices offset must be 192");
_Static_assert(offsetof(WT_WTSTickStruct, ask_qty) == 432, "WTSTickStruct.ask_qty offset must be 432");

_Static_assert(sizeof(WT_WTSTransStruct) == 112, "WTSTransStruct size must be 112");
_Static_assert(offsetof(WT_WTSTransStruct, index) == 64, "WTSTransStruct.index offset must be 64");
_Static_assert(offsetof(WT_WTSTransStruct, volume) == 88, "WTSTransStruct.volume offset must be 88");
_Static_assert(offsetof(WT_WTSTransStruct, bidorder) == 104, "WTSTransStruct.bidorder offset must be 104");

_Static_assert(sizeof(WT_WTSOrdDtlStruct) == 96, "WTSOrdDtlStruct size must be 96");
_Static_assert(offsetof(WT_WTSOrdDtlStruct, index) == 64, "WTSOrdDtlStruct.index offset must be 64");
_Static_assert(offsetof(WT_WTSOrdDtlStruct, otype) == 88, "WTSOrdDtlStruct.otype offset must be 88");

_Static_assert(sizeof(WT_WTSOrdQueStruct) == 280, "WTSOrdQueStruct size must be 280");
_Static_assert(offsetof(WT_WTSOrdQueStruct, price) == 64, "WTSOrdQueStruct.price offset must be 64");
_Static_assert(offsetof(WT_WTSOrdQueStruct, volumes) == 80, "WTSOrdQueStruct.volumes offset must be 80");

/* Common callback typedefs matching PorterDefs.h */
typedef void(WT_PORTER_FLAG *wt_cb_get_bars)(wt_ctx_handler_t cHandle, const char* stdCode, const char* period, WT_WTSBarStruct* bar, uint32_t count, bool isLast);
typedef void(WT_PORTER_FLAG *wt_cb_get_ticks)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSTickStruct* tick, uint32_t count, bool isLast);
typedef void(WT_PORTER_FLAG *wt_cb_get_position)(wt_ctx_handler_t cHandle, const char* stdCode, double position, bool isLast);
typedef void(WT_PORTER_FLAG *wt_cb_stra_init)(wt_ctx_handler_t cHandle);
typedef void(WT_PORTER_FLAG *wt_cb_session_evt)(wt_ctx_handler_t cHandle, uint32_t curTDate, bool isBegin);
typedef void(WT_PORTER_FLAG *wt_cb_stra_tick)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSTickStruct* tick);
typedef void(WT_PORTER_FLAG *wt_cb_stra_calc)(wt_ctx_handler_t cHandle, uint32_t uDate, uint32_t uTime);
typedef void(WT_PORTER_FLAG *wt_cb_stra_bar)(wt_ctx_handler_t cHandle, const char* stdCode, const char* period, WT_WTSBarStruct* newBar);
typedef void(WT_PORTER_FLAG *wt_cb_stra_cond_trigger)(wt_ctx_handler_t cHandle, const char* stdCode, double target, double price, const char* usertag);
typedef void(WT_PORTER_FLAG *wt_cb_event)(uint32_t evtId, uint32_t curDate, uint32_t curTime);

typedef void(WT_PORTER_FLAG *wt_cb_ordque)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSOrdQueStruct* ordQue);
typedef void(WT_PORTER_FLAG *wt_cb_get_ordque)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSOrdQueStruct* ordQue, uint32_t count, bool isLast);
typedef void(WT_PORTER_FLAG *wt_cb_orddtl)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSOrdDtlStruct* ordDtl);
typedef void(WT_PORTER_FLAG *wt_cb_get_orddtl)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSOrdDtlStruct* ordDtl, uint32_t count, bool isLast);
typedef void(WT_PORTER_FLAG *wt_cb_trans)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSTransStruct* trans);
typedef void(WT_PORTER_FLAG *wt_cb_get_trans)(wt_ctx_handler_t cHandle, const char* stdCode, WT_WTSTransStruct* trans, uint32_t count, bool isLast);

typedef void(WT_PORTER_FLAG *wt_cb_hft_channel)(wt_ctx_handler_t cHandle, const char* trader, uint32_t evtid);
typedef void(WT_PORTER_FLAG *wt_cb_hft_ord)(wt_ctx_handler_t cHandle, uint32_t localid, const char* stdCode, bool isBuy, double totalQty, double leftQty, double price, bool isCanceled, const char* userTag);
typedef void(WT_PORTER_FLAG *wt_cb_hft_trd)(wt_ctx_handler_t cHandle, uint32_t localid, const char* stdCode, bool isBuy, double vol, double price, const char* userTag);
typedef void(WT_PORTER_FLAG *wt_cb_hft_entrust)(wt_ctx_handler_t cHandle, uint32_t localid, const char* stdCode, bool bSuccess, const char* message, const char* userTag);
typedef void(WT_PORTER_FLAG *wt_cb_hft_pos)(wt_ctx_handler_t cHandle, const char* stdCode, bool isLong, double prevol, double preavail, double newvol, double newavail);

typedef void(WT_PORTER_FLAG *wt_cb_parser_evt)(uint32_t evtId, const char* id);
typedef void(WT_PORTER_FLAG *wt_cb_parser_sub)(const char* id, const char* fullCode, bool isForSub);
typedef void(WT_PORTER_FLAG *wt_cb_exec_init)(const char* id);
typedef void(WT_PORTER_FLAG *wt_cb_exec_cmd)(const char* id, const char* stdCode, double targetPos);

typedef bool(WT_PORTER_FLAG *wt_cb_load_bars)(const char* stdCode, const char* period);
typedef bool(WT_PORTER_FLAG *wt_cb_load_adj)(const char* stdCode);
typedef bool(WT_PORTER_FLAG *wt_cb_load_ticks)(const char* stdCode, uint32_t uDate);

/* ==================== WtBtPorter (Backtest) ==================== */
int         wtbt_open(const char* path, char* errBuf, size_t errCap);
void        wtbt_close(void);
const char* wtbt_get_version(void);
const char* wtbt_get_raw_stdcode(const char* stdCode);
void        wtbt_register_callbacks(void);
void        wtbt_register_hft_callbacks(void);
void        wtbt_register_sel_callbacks(void);
void        wtbt_register_ext_data_loader(bool autoTrans);
void        wtbt_feed_raw_bars(WT_WTSBarStruct* bars, uint32_t count);
void        wtbt_feed_raw_ticks(WT_WTSTickStruct* ticks, uint32_t count);
void        wtbt_init_backtest(const char* logProfile, bool isFile, const char* outDir);
void        wtbt_config_backtest(const char* cfgFile, bool isFile);
void        wtbt_set_time_range(uint64_t stime, uint64_t etime);
void        wtbt_enable_tick(bool enabled);
uint64_t    wtbt_init_cta_mocker(const char* name, int slippage, bool hook, bool persistData, bool incremental, bool ratioSlp);
uint64_t    wtbt_init_hft_mocker(const char* name, bool hook);
uint64_t    wtbt_init_sel_mocker(const char* name, uint32_t date, uint32_t time, const char* period, const char* trdtpl, const char* session, int slippage, bool ratioSlp);
void        wtbt_run_backtest(bool needDump, bool async);
void        wtbt_stop_backtest(void);
void        wtbt_release_backtest(void);

/* Backtest CTA */
uint32_t    wtbt_cta_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt, bool isMain);
uint32_t    wtbt_cta_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
double      wtbt_cta_get_position(uint64_t handle, const char* stdCode, bool onlyValid, const char* openTag);
void        wtbt_cta_get_all_position(uint64_t handle);
double      wtbt_cta_get_position_avgpx(uint64_t handle, const char* stdCode);
double      wtbt_cta_get_position_profit(uint64_t handle, const char* stdCode);
uint64_t    wtbt_cta_get_detail_entertime(uint64_t handle, const char* stdCode, const char* openTag);
double      wtbt_cta_get_detail_cost(uint64_t handle, const char* stdCode, const char* openTag);
double      wtbt_cta_get_detail_profit(uint64_t handle, const char* stdCode, const char* openTag, int flag);
uint64_t    wtbt_cta_get_first_entertime(uint64_t handle, const char* stdCode);
uint64_t    wtbt_cta_get_last_entertime(uint64_t handle, const char* stdCode);
uint64_t    wtbt_cta_get_last_exittime(uint64_t handle, const char* stdCode);
double      wtbt_cta_get_last_enterprice(uint64_t handle, const char* stdCode);
const char* wtbt_cta_get_last_entertag(uint64_t handle, const char* stdCode);
double      wtbt_cta_get_fund_data(uint64_t handle, int flag);
double      wtbt_cta_get_price(const char* stdCode);
double      wtbt_cta_get_day_price(const char* stdCode, int flag);
uint32_t    wtbt_cta_get_date(void);
uint32_t    wtbt_cta_get_time(void);
uint32_t    wtbt_cta_get_tdate(void);
void        wtbt_cta_set_position(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtbt_cta_enter_long(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtbt_cta_exit_long(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtbt_cta_enter_short(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtbt_cta_exit_short(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtbt_cta_sub_bar_events(uint64_t handle, const char* stdCode, const char* period);
void        wtbt_cta_sub_ticks(uint64_t handle, const char* stdCode);
void        wtbt_cta_log_text(uint64_t handle, uint32_t level, const char* message);
const char* wtbt_cta_load_userdata(uint64_t handle, const char* key, const char* defVal);
void        wtbt_cta_save_userdata(uint64_t handle, const char* key, const char* val);
void        wtbt_cta_set_chart_kline(uint64_t handle, const char* stdCode, const char* period);
void        wtbt_cta_add_chart_mark(uint64_t handle, double price, const char* icon, const char* tag);
void        wtbt_cta_register_index(uint64_t handle, const char* idxName, uint32_t indexType);
bool        wtbt_cta_register_index_line(uint64_t handle, const char* idxName, const char* lineName, uint32_t lineType);
bool        wtbt_cta_add_index_baseline(uint64_t handle, const char* idxName, const char* lineName, double val);
bool        wtbt_cta_set_index_value(uint64_t handle, const char* idxName, const char* lineName, double val);

/* Backtest HFT */
double      wtbt_hft_get_position(uint64_t handle, const char* stdCode, bool onlyValid);
double      wtbt_hft_get_position_profit(uint64_t handle, const char* stdCode);
double      wtbt_hft_get_position_avgpx(uint64_t handle, const char* stdCode);
double      wtbt_hft_get_undone(uint64_t handle, const char* stdCode);
double      wtbt_hft_get_price(const char* stdCode);
uint32_t    wtbt_hft_get_date(void);
uint32_t    wtbt_hft_get_time(void);
uint32_t    wtbt_hft_get_secs(void);
uint32_t    wtbt_hft_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt);
uint32_t    wtbt_hft_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
uint32_t    wtbt_hft_get_ordque(uint64_t handle, const char* stdCode, uint32_t count);
uint32_t    wtbt_hft_get_orddtl(uint64_t handle, const char* stdCode, uint32_t count);
uint32_t    wtbt_hft_get_trans(uint64_t handle, const char* stdCode, uint32_t count);
void        wtbt_hft_log_text(uint64_t handle, uint32_t level, const char* message);
void        wtbt_hft_sub_ticks(uint64_t handle, const char* stdCode);
void        wtbt_hft_sub_ordque(uint64_t handle, const char* stdCode);
void        wtbt_hft_sub_orddtl(uint64_t handle, const char* stdCode);
void        wtbt_hft_sub_trans(uint64_t handle, const char* stdCode);
bool        wtbt_hft_cancel(uint64_t handle, uint32_t localid);
const char* wtbt_hft_cancel_all(uint64_t handle, const char* stdCode, bool isBuy);
const char* wtbt_hft_buy(uint64_t handle, const char* stdCode, double price, double qty, const char* userTag, int flag);
const char* wtbt_hft_sell(uint64_t handle, const char* stdCode, double price, double qty, const char* userTag, int flag);
void        wtbt_hft_save_userdata(uint64_t handle, const char* key, const char* val);
const char* wtbt_hft_load_userdata(uint64_t handle, const char* key, const char* defVal);

/* Backtest SEL */
double      wtbt_sel_get_position(uint64_t handle, const char* stdCode, bool onlyValid, const char* openTag);
void        wtbt_sel_set_position(uint64_t handle, const char* stdCode, double qty, const char* userTag);
void        wtbt_sel_get_all_position(uint64_t handle);
double      wtbt_sel_get_price(const char* stdCode);
double      wtbt_sel_get_day_price(const char* stdCode, int flag);
double      wtbt_sel_get_fund_data(uint64_t handle, int flag);
uint32_t    wtbt_sel_get_tdate(void);
uint32_t    wtbt_sel_get_date(void);
uint32_t    wtbt_sel_get_time(void);
uint32_t    wtbt_sel_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt);
uint32_t    wtbt_sel_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
void        wtbt_sel_sub_ticks(uint64_t handle, const char* stdCode);
void        wtbt_sel_log_text(uint64_t handle, uint32_t level, const char* message);
void        wtbt_sel_save_userdata(uint64_t handle, const char* key, const char* val);
const char* wtbt_sel_load_userdata(uint64_t handle, const char* key, const char* defVal);

/* ==================== WtPorter (Online) ==================== */
int         wtrt_open(const char* path, char* errBuf, size_t errCap);
void        wtrt_close(void);
const char* wtrt_get_version(void);
const char* wtrt_get_raw_stdcode(const char* stdCode);
void        wtrt_register_cta_callbacks(void);
void        wtrt_register_sel_callbacks(void);
void        wtrt_register_hft_callbacks(void);
void        wtrt_register_parser_callbacks(void);
void        wtrt_register_exec_callbacks(void);
void        wtrt_init_porter(const char* logCfg, bool isFile, const char* genDir);
void        wtrt_config_porter(const char* cfgFile, bool isFile);
void        wtrt_run_porter(bool async);
void        wtrt_release_porter(void);
bool        wtrt_create_ext_parser(const char* id);
bool        wtrt_create_ext_executer(const char* id);
void        wtrt_parser_push_quote(const char* id, WT_WTSTickStruct* curTick, uint32_t procFlag);
uint64_t    wtrt_create_cta_context(const char* name, int slippage);
uint64_t    wtrt_create_sel_context(const char* name, uint32_t date, uint32_t time, const char* period, const char* trdtpl, const char* session, int slippage);
uint64_t    wtrt_create_hft_context(const char* name, const char* trader, bool agent, int slippage);

/* Online CTA */
uint32_t    wtrt_cta_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt, bool isMain);
uint32_t    wtrt_cta_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
double      wtrt_cta_get_position(uint64_t handle, const char* stdCode, bool onlyValid, const char* openTag);
void        wtrt_cta_get_all_position(uint64_t handle);
double      wtrt_cta_get_position_avgpx(uint64_t handle, const char* stdCode);
double      wtrt_cta_get_position_profit(uint64_t handle, const char* stdCode);
uint64_t    wtrt_cta_get_detail_entertime(uint64_t handle, const char* stdCode, const char* openTag);
double      wtrt_cta_get_detail_cost(uint64_t handle, const char* stdCode, const char* openTag);
double      wtrt_cta_get_detail_profit(uint64_t handle, const char* stdCode, const char* openTag, int flag);
uint64_t    wtrt_cta_get_first_entertime(uint64_t handle, const char* stdCode);
uint64_t    wtrt_cta_get_last_entertime(uint64_t handle, const char* stdCode);
uint64_t    wtrt_cta_get_last_exittime(uint64_t handle, const char* stdCode);
double      wtrt_cta_get_last_enterprice(uint64_t handle, const char* stdCode);
const char* wtrt_cta_get_last_entertag(uint64_t handle, const char* stdCode);
double      wtrt_cta_get_fund_data(uint64_t handle, int flag);
double      wtrt_cta_get_price(const char* stdCode);
double      wtrt_cta_get_day_price(const char* stdCode, int flag);
uint32_t    wtrt_cta_get_date(void);
uint32_t    wtrt_cta_get_time(void);
uint32_t    wtrt_cta_get_tdate(void);
void        wtrt_cta_set_position(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtrt_cta_enter_long(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtrt_cta_exit_long(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtrt_cta_enter_short(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtrt_cta_exit_short(uint64_t handle, const char* stdCode, double qty, const char* userTag, double limitPrice, double stopPrice);
void        wtrt_cta_sub_bar_events(uint64_t handle, const char* stdCode, const char* period);
void        wtrt_cta_sub_ticks(uint64_t handle, const char* stdCode);
void        wtrt_cta_log_text(uint64_t handle, uint32_t level, const char* message);
const char* wtrt_cta_load_userdata(uint64_t handle, const char* key, const char* defVal);
void        wtrt_cta_save_userdata(uint64_t handle, const char* key, const char* val);
void        wtrt_cta_set_chart_kline(uint64_t handle, const char* stdCode, const char* period);
void        wtrt_cta_add_chart_mark(uint64_t handle, double price, const char* icon, const char* tag);
void        wtrt_cta_register_index(uint64_t handle, const char* idxName, uint32_t indexType);
bool        wtrt_cta_register_index_line(uint64_t handle, const char* idxName, const char* lineName, uint32_t lineType);
bool        wtrt_cta_add_index_baseline(uint64_t handle, const char* idxName, const char* lineName, double val);
bool        wtrt_cta_set_index_value(uint64_t handle, const char* idxName, const char* lineName, double val);

/* Online HFT */
double      wtrt_hft_get_position(uint64_t handle, const char* stdCode, bool onlyValid);
double      wtrt_hft_get_position_profit(uint64_t handle, const char* stdCode);
double      wtrt_hft_get_position_avgpx(uint64_t handle, const char* stdCode);
double      wtrt_hft_get_undone(uint64_t handle, const char* stdCode);
double      wtrt_hft_get_price(const char* stdCode);
uint32_t    wtrt_hft_get_date(void);
uint32_t    wtrt_hft_get_time(void);
uint32_t    wtrt_hft_get_secs(void);
uint32_t    wtrt_hft_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt);
uint32_t    wtrt_hft_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
uint32_t    wtrt_hft_get_ordque(uint64_t handle, const char* stdCode, uint32_t count);
uint32_t    wtrt_hft_get_orddtl(uint64_t handle, const char* stdCode, uint32_t count);
uint32_t    wtrt_hft_get_trans(uint64_t handle, const char* stdCode, uint32_t count);
void        wtrt_hft_log_text(uint64_t handle, uint32_t level, const char* message);
void        wtrt_hft_sub_ticks(uint64_t handle, const char* stdCode);
void        wtrt_hft_sub_ordque(uint64_t handle, const char* stdCode);
void        wtrt_hft_sub_orddtl(uint64_t handle, const char* stdCode);
void        wtrt_hft_sub_trans(uint64_t handle, const char* stdCode);
bool        wtrt_hft_cancel(uint64_t handle, uint32_t localid);
const char* wtrt_hft_cancel_all(uint64_t handle, const char* stdCode, bool isBuy);
const char* wtrt_hft_buy(uint64_t handle, const char* stdCode, double price, double qty, const char* userTag, int flag);
const char* wtrt_hft_sell(uint64_t handle, const char* stdCode, double price, double qty, const char* userTag, int flag);
void        wtrt_hft_save_userdata(uint64_t handle, const char* key, const char* val);
const char* wtrt_hft_load_userdata(uint64_t handle, const char* key, const char* defVal);

/* Online SEL */
double      wtrt_sel_get_position(uint64_t handle, const char* stdCode, bool onlyValid, const char* openTag);
void        wtrt_sel_set_position(uint64_t handle, const char* stdCode, double qty, const char* userTag);
void        wtrt_sel_get_all_position(uint64_t handle);
double      wtrt_sel_get_price(const char* stdCode);
double      wtrt_sel_get_day_price(const char* stdCode, int flag);
double      wtrt_sel_get_fund_data(uint64_t handle, int flag);
uint32_t    wtrt_sel_get_tdate(void);
uint32_t    wtrt_sel_get_date(void);
uint32_t    wtrt_sel_get_time(void);
uint32_t    wtrt_sel_get_bars(uint64_t handle, const char* stdCode, const char* period, uint32_t barCnt);
uint32_t    wtrt_sel_get_ticks(uint64_t handle, const char* stdCode, uint32_t tickCnt);
void        wtrt_sel_sub_ticks(uint64_t handle, const char* stdCode);
void        wtrt_sel_log_text(uint64_t handle, uint32_t level, const char* message);
void        wtrt_sel_save_userdata(uint64_t handle, const char* key, const char* val);
const char* wtrt_sel_load_userdata(uint64_t handle, const char* key, const char* defVal);

/* Layout report helpers for runtime abi-check */
size_t      wtbt_bar_struct_size(void);
size_t      wtbt_tick_struct_size(void);
size_t      wtbt_trans_struct_size(void);
size_t      wtbt_orddtl_struct_size(void);
size_t      wtbt_ordque_struct_size(void);
size_t      wtbt_ctx_handler_size(void);

#endif /* WT_GO_CBRIDGE_H */
