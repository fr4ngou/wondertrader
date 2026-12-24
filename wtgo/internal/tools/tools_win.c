//go:build cgo && windows

#include "../porter/cbridge.h"

#include <windows.h>
#include <stdio.h>
#include <string.h>

static SRWLOCK g_open_lock = SRWLOCK_INIT;

extern void goDtGetBars(WT_WTSBarStruct* bars, uint32_t count, int isLast);
extern void goDtGetTicks(WT_WTSTickStruct* ticks, uint32_t count, int isLast);
extern void goDtGetOrdQue(WT_WTSOrdQueStruct* items, uint32_t count, int isLast);
extern void goDtGetOrdDtl(WT_WTSOrdDtlStruct* items, uint32_t count, int isLast);
extern void goDtGetTrans(WT_WTSTransStruct* items, uint32_t count, int isLast);
extern void goMqMessage(uint32_t id, char* topic, char* data, uint32_t dataLen);

extern void goDpParserEvt(uint32_t evtId, char* id);
extern void goDpParserSub(char* id, char* fullCode, int isForSub);
extern int  goDpDumpBars(char* id, char* stdCode, char* period, WT_WTSBarStruct* bars, uint32_t count);
extern int  goDpDumpTicks(char* id, char* stdCode, uint32_t uDate, WT_WTSTickStruct* ticks, uint32_t count);

extern void goTdAccount(int isLast);
extern void goTdOrder(int isLast);
extern void goTdTrade(int isLast);
extern void goTdPosition(int isLast);

typedef void(WT_PORTER_FLAG *dt_cb_log)(const char*);
typedef void(WT_PORTER_FLAG *dt_cb_cnt)(uint32_t);
typedef void(WT_PORTER_FLAG *dt_cb_bars)(WT_WTSBarStruct*, uint32_t, bool);
typedef void(WT_PORTER_FLAG *dt_cb_ticks)(WT_WTSTickStruct*, uint32_t, bool);
typedef void(WT_PORTER_FLAG *dt_cb_ordque)(WT_WTSOrdQueStruct*, uint32_t, bool);
typedef void(WT_PORTER_FLAG *dt_cb_orddtl)(WT_WTSOrdDtlStruct*, uint32_t, bool);
typedef void(WT_PORTER_FLAG *dt_cb_trans)(WT_WTSTransStruct*, uint32_t, bool);
typedef void(WT_PORTER_FLAG *mq_cb_msg)(uint32_t, const char*, const char*, uint32_t);

typedef void(WT_PORTER_FLAG *dp_cb_parser_evt)(uint32_t, const char*);
typedef void(WT_PORTER_FLAG *dp_cb_parser_sub)(const char*, const char*, bool);
typedef bool(WT_PORTER_FLAG *dp_cb_dump_bars)(const char*, const char*, const char*, WT_WTSBarStruct*, uint32_t);
typedef bool(WT_PORTER_FLAG *dp_cb_dump_ticks)(const char*, const char*, uint32_t, WT_WTSTickStruct*, uint32_t);

typedef void(WT_PORTER_FLAG *td_cb_account)(const char*, uint32_t, const char*, double, double, double, double, double, double, double, double, double, bool);
typedef void(WT_PORTER_FLAG *td_cb_order)(const char*, const char*, const char*, uint32_t, const char*, uint32_t, uint32_t, double, double, double, double, uint32_t, uint32_t, uint64_t, uint32_t, const char*, bool);
typedef void(WT_PORTER_FLAG *td_cb_trade)(const char*, const char*, const char*, uint32_t, const char*, const char*, uint32_t, uint32_t, double, double, double, uint32_t, uint32_t, uint64_t, bool);
typedef void(WT_PORTER_FLAG *td_cb_position)(const char*, const char*, const char*, uint32_t, uint32_t, double, double, double, double, double, uint32_t, bool);

static void WT_PORTER_FLAG t_dt_bars(WT_WTSBarStruct* b, uint32_t c, bool l) { goDtGetBars(b, c, l ? 1 : 0); }
static void WT_PORTER_FLAG t_dt_ticks(WT_WTSTickStruct* t, uint32_t c, bool l) { goDtGetTicks(t, c, l ? 1 : 0); }
static void WT_PORTER_FLAG t_dt_que(WT_WTSOrdQueStruct* q, uint32_t c, bool l) { goDtGetOrdQue(q, c, l ? 1 : 0); }
static void WT_PORTER_FLAG t_dt_dtl(WT_WTSOrdDtlStruct* d, uint32_t c, bool l) { goDtGetOrdDtl(d, c, l ? 1 : 0); }
static void WT_PORTER_FLAG t_dt_trn(WT_WTSTransStruct* x, uint32_t c, bool l) { goDtGetTrans(x, c, l ? 1 : 0); }
static void WT_PORTER_FLAG t_dt_cnt(uint32_t c) { (void)c; }
static void WT_PORTER_FLAG t_mq_msg(uint32_t id, const char* topic, const char* data, uint32_t len) { goMqMessage(id, (char*)topic, (char*)data, len); }

static void WT_PORTER_FLAG t_dp_evt(uint32_t evtId, const char* id) { goDpParserEvt(evtId, (char*)id); }
static void WT_PORTER_FLAG t_dp_sub(const char* id, const char* fullCode, bool isForSub) { goDpParserSub((char*)id, (char*)fullCode, isForSub ? 1 : 0); }
static bool WT_PORTER_FLAG t_dp_dump_bars(const char* id, const char* code, const char* per, WT_WTSBarStruct* bars, uint32_t cnt) { return goDpDumpBars((char*)id, (char*)code, (char*)per, bars, cnt) != 0; }
static bool WT_PORTER_FLAG t_dp_dump_ticks(const char* id, const char* code, uint32_t uDate, WT_WTSTickStruct* ticks, uint32_t cnt) { return goDpDumpTicks((char*)id, (char*)code, uDate, ticks, cnt) != 0; }

static void WT_PORTER_FLAG t_td_acc(const char* a, uint32_t b, const char* c, double d, double e, double f, double g, double h, double i, double j, double k, double l, bool last) {
    (void)a; (void)b; (void)c; (void)d; (void)e; (void)f; (void)g; (void)h; (void)i; (void)j; (void)k; (void)l;
    goTdAccount(last ? 1 : 0);
}
static void WT_PORTER_FLAG t_td_ord(const char* a, const char* b, const char* c, uint32_t d, const char* e, uint32_t f, uint32_t g, double h, double i, double j, double k, uint32_t l, uint32_t m, uint64_t n, uint32_t o, const char* p, bool last) {
    (void)a; (void)b; (void)c; (void)d; (void)e; (void)f; (void)g; (void)h; (void)i; (void)j; (void)k; (void)l; (void)m; (void)n; (void)o; (void)p;
    goTdOrder(last ? 1 : 0);
}
static void WT_PORTER_FLAG t_td_trd(const char* a, const char* b, const char* c, uint32_t d, const char* e, const char* f, uint32_t g, uint32_t h, double i, double j, double k, uint32_t l, uint32_t m, uint64_t n, bool last) {
    (void)a; (void)b; (void)c; (void)d; (void)e; (void)f; (void)g; (void)h; (void)i; (void)j; (void)k; (void)l; (void)m; (void)n;
    goTdTrade(last ? 1 : 0);
}
static void WT_PORTER_FLAG t_td_pos(const char* a, const char* b, const char* c, uint32_t d, uint32_t e, double f, double g, double h, double i, double j, uint32_t k, bool last) {
    (void)a; (void)b; (void)c; (void)d; (void)e; (void)f; (void)g; (void)h; (void)i; (void)j; (void)k;
    goTdPosition(last ? 1 : 0);
}

static void write_err(char* errBuf, size_t errCap, const char* msg) {
    if (errBuf && errCap > 0) snprintf(errBuf, errCap, "%s", msg ? msg : "unknown error");
}

static HMODULE load_dll_utf8(const char* path, char* errBuf, size_t errCap) {
    wchar_t wpath[MAX_PATH * 4];
    int n = MultiByteToWideChar(CP_UTF8, 0, path, -1, wpath, (int)(sizeof(wpath) / sizeof(wpath[0])));
    if (n <= 0) {
        write_err(errBuf, errCap, "MultiByteToWideChar failed for library path");
        return NULL;
    }
    HMODULE h = LoadLibraryExW(wpath, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
    if (!h) {
        char tmp[256];
        snprintf(tmp, sizeof(tmp), "LoadLibraryExW failed: winerr=%lu", (unsigned long)GetLastError());
        write_err(errBuf, errCap, tmp);
        return NULL;
    }
    return h;
}

static int load_sym(HMODULE h, const char* name, void** out, char* errBuf, size_t errCap) {
    FARPROC sym = GetProcAddress(h, name);
    if (!sym) {
        char tmp[256];
        snprintf(tmp, sizeof(tmp), "GetProcAddress(%s) failed: winerr=%lu", name, (unsigned long)GetLastError());
        write_err(errBuf, errCap, tmp);
        return -1;
    }
    *out = (void*)sym;
    return 0;
}

/* WtDtHelper */
typedef struct DtHelperApi {
    HMODULE h;
    uint32_t (WT_PORTER_FLAG *read_dsb_bars)(const char*, dt_cb_bars, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dsb_ticks)(const char*, dt_cb_ticks, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dmb_bars)(const char*, dt_cb_bars, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dmb_ticks)(const char*, dt_cb_ticks, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dsb_order_queues)(const char*, dt_cb_ordque, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dsb_order_details)(const char*, dt_cb_orddtl, dt_cb_cnt, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *read_dsb_transactions)(const char*, dt_cb_trans, dt_cb_cnt, dt_cb_log);
    bool     (WT_PORTER_FLAG *store_bars)(const char*, WT_WTSBarStruct*, int, const char*, dt_cb_log);
    bool     (WT_PORTER_FLAG *store_ticks)(const char*, WT_WTSTickStruct*, int, dt_cb_log);
    bool     (WT_PORTER_FLAG *store_order_queues)(const char*, WT_WTSOrdQueStruct*, int, dt_cb_log);
    bool     (WT_PORTER_FLAG *store_order_details)(const char*, WT_WTSOrdDtlStruct*, int, dt_cb_log);
    bool     (WT_PORTER_FLAG *store_transactions)(const char*, WT_WTSTransStruct*, int, dt_cb_log);
    void     (WT_PORTER_FLAG *dump_bars)(const char*, const char*, const char*, dt_cb_log);
    void     (WT_PORTER_FLAG *dump_ticks)(const char*, const char*, const char*, dt_cb_log);
    void     (WT_PORTER_FLAG *trans_csv_bars)(const char*, const char*, const char*, dt_cb_log);
    uint32_t (WT_PORTER_FLAG *resample_bars)(const char*, dt_cb_bars, dt_cb_cnt, uint64_t, uint64_t, const char*, uint32_t, const char*, dt_cb_log, bool);
} DtHelperApi;
static DtHelperApi g_dh;

int wtdh_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_dh.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_dh.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(read_dsb_bars); R(read_dsb_ticks); R(read_dmb_bars); R(read_dmb_ticks);
    R(read_dsb_order_queues); R(read_dsb_order_details); R(read_dsb_transactions);
    R(store_bars); R(store_ticks); R(store_order_queues); R(store_order_details); R(store_transactions);
    R(dump_bars); R(dump_ticks); R(trans_csv_bars); R(resample_bars);
#undef R
    g_dh.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
uint32_t wtdh_read_dsb_bars(const char* f) { return g_dh.read_dsb_bars(f, t_dt_bars, t_dt_cnt, NULL); }
uint32_t wtdh_read_dsb_ticks(const char* f) { return g_dh.read_dsb_ticks(f, t_dt_ticks, t_dt_cnt, NULL); }
uint32_t wtdh_read_dmb_bars(const char* f) { return g_dh.read_dmb_bars(f, t_dt_bars, t_dt_cnt, NULL); }
uint32_t wtdh_read_dmb_ticks(const char* f) { return g_dh.read_dmb_ticks(f, t_dt_ticks, t_dt_cnt, NULL); }
uint32_t wtdh_read_dsb_ordque(const char* f) { return g_dh.read_dsb_order_queues(f, t_dt_que, t_dt_cnt, NULL); }
uint32_t wtdh_read_dsb_orddtl(const char* f) { return g_dh.read_dsb_order_details(f, t_dt_dtl, t_dt_cnt, NULL); }
uint32_t wtdh_read_dsb_trans(const char* f) { return g_dh.read_dsb_transactions(f, t_dt_trn, t_dt_cnt, NULL); }
bool wtdh_store_bars(const char* f, WT_WTSBarStruct* b, int c, const char* p) { return g_dh.store_bars(f, b, c, p, NULL); }
bool wtdh_store_ticks(const char* f, WT_WTSTickStruct* t, int c) { return g_dh.store_ticks(f, t, c, NULL); }
bool wtdh_store_ordque(const char* f, WT_WTSOrdQueStruct* q, int c) { return g_dh.store_order_queues(f, q, c, NULL); }
bool wtdh_store_orddtl(const char* f, WT_WTSOrdDtlStruct* d, int c) { return g_dh.store_order_details(f, d, c, NULL); }
bool wtdh_store_trans(const char* f, WT_WTSTransStruct* x, int c) { return g_dh.store_transactions(f, x, c, NULL); }
void wtdh_dump_bars(const char* b, const char* c, const char* fl) { g_dh.dump_bars(b, c, fl, NULL); }
void wtdh_dump_ticks(const char* b, const char* c, const char* fl) { g_dh.dump_ticks(b, c, fl, NULL); }
void wtdh_trans_csv_bars(const char* c, const char* b, const char* p) { g_dh.trans_csv_bars(c, b, p, NULL); }
uint32_t wtdh_resample_bars(const char* f, uint64_t s, uint64_t e, const char* p, uint32_t t, const char* sess) {
    return g_dh.resample_bars(f, t_dt_bars, t_dt_cnt, s, e, p, t, sess, NULL, false);
}

/* WtMsgQue (note WT typo: regiter_callbacks) */
typedef struct MsgQueApi {
    HMODULE h;
    void     (WT_PORTER_FLAG *regiter_callbacks)(dt_cb_log);
    uint32_t (WT_PORTER_FLAG *create_server)(const char*, bool);
    void     (WT_PORTER_FLAG *destroy_server)(uint32_t);
    void     (WT_PORTER_FLAG *publish_message)(uint32_t, const char*, const char*, uint32_t);
    uint32_t (WT_PORTER_FLAG *create_client)(const char*, mq_cb_msg);
    void     (WT_PORTER_FLAG *destroy_client)(uint32_t);
    void     (WT_PORTER_FLAG *subscribe_topic)(uint32_t, const char*);
    void     (WT_PORTER_FLAG *start_client)(uint32_t);
} MsgQueApi;
static MsgQueApi g_mq;

int wtmq_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_mq.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_mq.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(regiter_callbacks); R(create_server); R(destroy_server); R(publish_message);
    R(create_client); R(destroy_client); R(subscribe_topic); R(start_client);
#undef R
    g_mq.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
uint32_t wtmq_create_server(const char* url, bool confirm) { return g_mq.create_server(url, confirm); }
void wtmq_destroy_server(uint32_t id) { g_mq.destroy_server(id); }
void wtmq_publish(uint32_t id, const char* topic, const char* data, uint32_t len) { g_mq.publish_message(id, topic, data, len); }
uint32_t wtmq_create_client(const char* url) { return g_mq.create_client(url, t_mq_msg); }
void wtmq_destroy_client(uint32_t id) { g_mq.destroy_client(id); }
void wtmq_subscribe(uint32_t id, const char* topic) { g_mq.subscribe_topic(id, topic); }
void wtmq_start_client(uint32_t id) { g_mq.start_client(id); }

/* WtDtServo */
typedef struct DtServoApi {
    HMODULE h;
    void        (WT_PORTER_FLAG *initialize)(const char*, bool, const char*, void*, void*);
    const char* (WT_PORTER_FLAG *get_version)(void);
    uint32_t    (WT_PORTER_FLAG *get_bars_by_count)(const char*, const char*, uint32_t, uint64_t, dt_cb_bars, dt_cb_cnt);
    uint32_t    (WT_PORTER_FLAG *get_bars_by_range)(const char*, const char*, uint64_t, uint64_t, dt_cb_bars, dt_cb_cnt);
    uint32_t    (WT_PORTER_FLAG *get_bars_by_date)(const char*, const char*, uint32_t, dt_cb_bars, dt_cb_cnt);
    uint32_t    (WT_PORTER_FLAG *get_ticks_by_count)(const char*, uint32_t, uint64_t, dt_cb_ticks, dt_cb_cnt);
    uint32_t    (WT_PORTER_FLAG *get_ticks_by_range)(const char*, uint64_t, uint64_t, dt_cb_ticks, dt_cb_cnt);
    uint32_t    (WT_PORTER_FLAG *get_ticks_by_date)(const char*, uint32_t, dt_cb_ticks, dt_cb_cnt);
    void        (WT_PORTER_FLAG *clear_cache)(void);
} DtServoApi;
static DtServoApi g_sv;

int wtsv_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_sv.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_sv.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(initialize); R(get_version);
    R(get_bars_by_count); R(get_bars_by_range); R(get_bars_by_date);
    R(get_ticks_by_count); R(get_ticks_by_range); R(get_ticks_by_date);
    R(clear_cache);
#undef R
    g_sv.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
void wtsv_init(const char* cfgFile, bool isFile, const char* logCfg) { g_sv.initialize(cfgFile, isFile, logCfg, NULL, NULL); }
const char* wtsv_version(void) { return g_sv.get_version(); }
uint32_t wtsv_get_bars_by_count(const char* code, const char* period, uint32_t count, uint64_t endTime) {
    return g_sv.get_bars_by_count(code, period, count, endTime, t_dt_bars, t_dt_cnt);
}
uint32_t wtsv_get_bars_by_range(const char* code, const char* period, uint64_t beginTime, uint64_t endTime) {
    return g_sv.get_bars_by_range(code, period, beginTime, endTime, t_dt_bars, t_dt_cnt);
}
uint32_t wtsv_get_bars_by_date(const char* code, const char* period, uint32_t uDate) {
    return g_sv.get_bars_by_date(code, period, uDate, t_dt_bars, t_dt_cnt);
}
uint32_t wtsv_get_ticks_by_count(const char* code, uint32_t count, uint64_t endTime) {
    return g_sv.get_ticks_by_count(code, count, endTime, t_dt_ticks, t_dt_cnt);
}
uint32_t wtsv_get_ticks_by_range(const char* code, uint64_t beginTime, uint64_t endTime) {
    return g_sv.get_ticks_by_range(code, beginTime, endTime, t_dt_ticks, t_dt_cnt);
}
uint32_t wtsv_get_ticks_by_date(const char* code, uint32_t uDate) {
    return g_sv.get_ticks_by_date(code, uDate, t_dt_ticks, t_dt_cnt);
}
void wtsv_clear_cache(void) { if (g_sv.clear_cache) g_sv.clear_cache(); }

/* WtDtPorter */
typedef struct DtPorterApi {
    HMODULE h;
    void        (WT_PORTER_FLAG *initialize)(const char*, const char*, bool, bool);
    void        (WT_PORTER_FLAG *start)(bool);
    const char* (WT_PORTER_FLAG *get_version)(void);
    bool        (WT_PORTER_FLAG *create_ext_parser)(const char*);
    void        (WT_PORTER_FLAG *register_parser_callbacks)(dp_cb_parser_evt, dp_cb_parser_sub);
    void        (WT_PORTER_FLAG *parser_push_quote)(const char*, WT_WTSTickStruct*, uint32_t);
    bool        (WT_PORTER_FLAG *create_ext_dumper)(const char*);
    void        (WT_PORTER_FLAG *register_extended_dumper)(dp_cb_dump_bars, dp_cb_dump_ticks);
} DtPorterApi;
static DtPorterApi g_dp;

int wtdp_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_dp.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_dp.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(initialize); R(start); R(get_version);
    R(create_ext_parser); R(register_parser_callbacks); R(parser_push_quote);
    R(create_ext_dumper); R(register_extended_dumper);
#undef R
    g_dp.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
void wtdp_init(const char* cfgFile, const char* logCfg, bool bCfgFile, bool bLogCfgFile) { g_dp.initialize(cfgFile, logCfg, bCfgFile, bLogCfgFile); }
void wtdp_start(bool async) { g_dp.start(async); }
const char* wtdp_version(void) { return g_dp.get_version(); }
bool wtdp_create_ext_parser(const char* id) { return g_dp.create_ext_parser(id); }
void wtdp_register_parser_callbacks(void) { g_dp.register_parser_callbacks(t_dp_evt, t_dp_sub); }
void wtdp_parser_push_quote(const char* id, WT_WTSTickStruct* t, uint32_t flag) { g_dp.parser_push_quote(id, t, flag); }
bool wtdp_create_ext_dumper(const char* id) { return g_dp.create_ext_dumper(id); }
void wtdp_register_extended_dumper(void) { g_dp.register_extended_dumper(t_dp_dump_bars, t_dp_dump_ticks); }

int wtdp_get_version(const char* path, char* out, size_t outCap, char* errBuf, size_t errCap) {
    if (wtdp_open(path, errBuf, errCap) != 0) return -1;
    snprintf(out, outCap, "%s", wtdp_version());
    return 0;
}

/* WtExecMon */
typedef struct ExecMonApi {
    HMODULE h;
    void        (WT_PORTER_FLAG *init_exec)(const char*, bool);
    void        (WT_PORTER_FLAG *config_exec)(const char*, bool);
    void        (WT_PORTER_FLAG *run_exec)(void);
    const char* (WT_PORTER_FLAG *get_version)(void);
    void        (WT_PORTER_FLAG *release_exec)(void);
    void        (WT_PORTER_FLAG *set_position)(const char*, double);
    void        (WT_PORTER_FLAG *commit_positions)(void);
} ExecMonApi;
static ExecMonApi g_ex;

int wtex_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_ex.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_ex.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(init_exec); R(config_exec); R(run_exec); R(get_version); R(release_exec); R(set_position); R(commit_positions);
#undef R
    g_ex.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
void wtex_init_exec(const char* logCfg, bool isFile) { g_ex.init_exec(logCfg, isFile); }
void wtex_config_exec(const char* cfgFile, bool isFile) { g_ex.config_exec(cfgFile, isFile); }
void wtex_run_exec(void) { g_ex.run_exec(); }
const char* wtex_version(void) { return g_ex.get_version(); }
void wtex_release_exec(void) { g_ex.release_exec(); }
void wtex_set_position(const char* code, double targetPos) { g_ex.set_position(code, targetPos); }
void wtex_commit_positions(void) { g_ex.commit_positions(); }

int wtex_get_version(const char* path, char* out, size_t outCap, char* errBuf, size_t errCap) {
    if (wtex_open(path, errBuf, errCap) != 0) return -1;
    snprintf(out, outCap, "%s", wtex_version());
    return 0;
}

/* TraderDumper */
typedef struct TraderDumperApi {
    HMODULE h;
    void (WT_PORTER_FLAG *register_callbacks)(td_cb_account, td_cb_order, td_cb_trade, td_cb_position);
    void (WT_PORTER_FLAG *init)(const char*);
    bool (WT_PORTER_FLAG *config)(const char*, bool);
    void (WT_PORTER_FLAG *run)(bool);
    void (WT_PORTER_FLAG *release)(void);
} TraderDumperApi;
static TraderDumperApi g_td;

int wttd_open(const char* path, char* errBuf, size_t errCap) {
    AcquireSRWLockExclusive(&g_open_lock);
    if (g_td.h) { ReleaseSRWLockExclusive(&g_open_lock); return 0; }
    HMODULE h = load_dll_utf8(path, errBuf, errCap);
    if (!h) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
#define R(f) if (load_sym(h, #f, (void**)&g_td.f, errBuf, errCap) != 0) { ReleaseSRWLockExclusive(&g_open_lock); return -1; }
    R(register_callbacks); R(init); R(config); R(run); R(release);
#undef R
    g_td.h = h;
    ReleaseSRWLockExclusive(&g_open_lock);
    return 0;
}
void wttd_register_callbacks(void) { g_td.register_callbacks(t_td_acc, t_td_ord, t_td_trd, t_td_pos); }
void wttd_init(const char* logProfile) { g_td.init(logProfile); }
bool wttd_config(const char* cfgFile, bool isFile) { return g_td.config(cfgFile, isFile); }
void wttd_run(bool bOnce) { g_td.run(bOnce); }
void wttd_release(void) { g_td.release(); }
