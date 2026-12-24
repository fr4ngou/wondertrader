package host

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
)

// HFTBacktestConfig configures one synchronous HFT backtest on WtBtPorter.
type HFTBacktestConfig struct {
	LibraryPath     string `json:"library_path"`
	RuntimeDir      string `json:"runtime_dir"`
	OutDir          string `json:"out_dir"`
	LogConfigPath   string `json:"log_config_path"`
	StorageDir      string `json:"storage_dir"`
	CommodityFile   string `json:"commodity_file"`
	ContractFile    string `json:"contract_file"`
	SessionFile     string `json:"session_file"`
	HolidayFile     string `json:"holiday_file"`
	FeesFile        string `json:"fees_file"`
	HotFile         string `json:"hot_file,omitempty"`
	ReplayerMode    string `json:"replayer_mode,omitempty"` // "wtp" (default) or "csv" (bin/ticks DSB)
	StartTime       uint64 `json:"stime"`
	EndTime         uint64 `json:"etime"`
	Hook               bool                         `json:"hook,omitempty"`
	AllowEmptySchedule bool                         `json:"allow_empty_schedule,omitempty"`
	SkipManifestChk    bool                         `json:"skip_manifest_check,omitempty"`
	CommodityRules     map[string]cta.CommodityRule `json:"-"`
}

// HFTBacktestResult summarizes an HFT backtest run.
type HFTBacktestResult struct {
	PorterVersion string    `json:"porter_version"`
	StrategyName  string    `json:"strategy_name"`
	Handle        uint64    `json:"handle"`
	Stats         hft.Stats `json:"stats"`
	OutDir        string    `json:"out_dir"`
	StrategyOut   string    `json:"strategy_out"`
}

type hftCtxImpl struct {
	handle    uint64
	mode      cta.RunMode
	subTicks  func(string) error
	subOrdQue func(string) error
	subOrdDtl func(string) error
	subTrans  func(string) error
	getBars   func(string, string, uint32) ([]cta.Bar, error)
	getTicks  func(string, uint32) ([]cta.Tick, error)
	getOrdQue func(string, uint32) ([]cta.OrdQue, error)
	getOrdDtl func(string, uint32) ([]cta.OrdDtl, error)
	getTrans  func(string, uint32) ([]cta.Trans, error)
	getPos    func(string, bool) float64
	getProfit func(string) float64
	getAvgPx  func(string) float64
	getUndone func(string) float64
	getPrice  func(string) float64
	getDate   func() uint32
	getTime   func() uint32
	getSecs   func() uint32
	buy       func(string, float64, float64, string, int) ([]uint32, error)
	sell      func(string, float64, float64, string, int) ([]uint32, error)
	cancel    func(uint32) bool
	cancelAll func(string, bool) ([]uint32, error)
	logText   func(cta.LogLevel, string)
	loadUD    func(string, string) string
	saveUD    func(string, string)
	statsMu   *sync.Mutex
	stats     *hft.Stats
	rules     map[string]cta.CommodityRule
	aborted   func() bool
	onAudit   auditWriterFunc
}

func (c *hftCtxImpl) withStats(fn func(*hft.Stats)) {
	if c.stats == nil {
		return
	}
	if c.statsMu != nil {
		c.statsMu.Lock()
		defer c.statsMu.Unlock()
	}
	fn(c.stats)
}

func (c *hftCtxImpl) isAborted() bool {
	return c.aborted != nil && c.aborted()
}

func (c *hftCtxImpl) validateOrder(op, code string, price, qty float64) error {
	sym, _, err := cta.ParseStdCode(code)
	if err != nil {
		return err
	}
	if math.IsNaN(qty) || math.IsInf(qty, 0) || qty <= 0 {
		return fmt.Errorf("invalid qty %v for %s (%s)", qty, op, code)
	}
	if math.IsNaN(price) || math.IsInf(price, 0) || price < 0 {
		return fmt.Errorf("invalid price %v for %s (%s)", price, op, code)
	}
	if rule, ok := lookupRule(c.rules, sym); ok {
		var curPos float64
		if op == "hft_sell" {
			curPos = c.getPos(code, false)
			if rule.LongOnly && (curPos <= 0 || qty > curPos+1e-6) {
				return fmt.Errorf("short sell qty=%v disallowed on long-only symbol %s (pos=%v)", qty, code, curPos)
			}
		}
		if rule.MinLots > 0 {
			isFullClose := op == "hft_sell" && curPos > 0 && math.Abs(qty-curPos) <= 1e-6
			if !isFullClose {
				rounded := math.Round(qty)
				if math.Abs(qty-rounded) > 1e-6 || int64(rounded)%int64(rule.MinLots) != 0 {
					return fmt.Errorf("%s qty %v not aligned to minLots=%d for %s", op, qty, rule.MinLots, code)
				}
			}
		}
	}
	return nil
}

func (c *hftCtxImpl) Handle() uint64                                   { return c.handle }
func (c *hftCtxImpl) Mode() cta.RunMode                                { return c.mode }
func (c *hftCtxImpl) SubTicks(code string) error                       { return c.subTicks(code) }
func (c *hftCtxImpl) SubOrdQue(code string) error                      { return c.subOrdQue(code) }
func (c *hftCtxImpl) SubOrdDtl(code string) error                      { return c.subOrdDtl(code) }
func (c *hftCtxImpl) SubTrans(code string) error                       { return c.subTrans(code) }
func (c *hftCtxImpl) GetBars(code, p string, n uint32) ([]cta.Bar, error) { return c.getBars(code, p, n) }
func (c *hftCtxImpl) GetTicks(code string, n uint32) ([]cta.Tick, error)  { return c.getTicks(code, n) }
func (c *hftCtxImpl) GetOrdQue(code string, n uint32) ([]cta.OrdQue, error) { return c.getOrdQue(code, n) }
func (c *hftCtxImpl) GetOrdDtl(code string, n uint32) ([]cta.OrdDtl, error) { return c.getOrdDtl(code, n) }
func (c *hftCtxImpl) GetTrans(code string, n uint32) ([]cta.Trans, error)   { return c.getTrans(code, n) }
func (c *hftCtxImpl) GetPosition(code string, v bool) float64          { return c.getPos(code, v) }
func (c *hftCtxImpl) GetPositionProfit(code string) float64            { return c.getProfit(code) }
func (c *hftCtxImpl) GetPositionAvgPx(code string) float64             { return c.getAvgPx(code) }
func (c *hftCtxImpl) GetUndone(code string) float64                    { return c.getUndone(code) }
func (c *hftCtxImpl) GetPrice(code string) float64                     { return c.getPrice(code) }
func (c *hftCtxImpl) GetDate() uint32                                  { return c.getDate() }
func (c *hftCtxImpl) GetTime() uint32                                  { return c.getTime() }
func (c *hftCtxImpl) GetSecs() uint32                                  { return c.getSecs() }
func (c *hftCtxImpl) Log(l cta.LogLevel, m string)                     { c.logText(l, m) }
func (c *hftCtxImpl) LoadUserData(k, d string) string                  { return c.loadUD(k, d) }
func (c *hftCtxImpl) SaveUserData(k, v string)                         { c.saveUD(k, v) }

func (c *hftCtxImpl) Buy(code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	if err := c.validateOrder("hft_buy", code, price, qty); err != nil {
		return nil, err
	}
	if c.mode == cta.ModeOnlineReadOnly {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_buy", code, qty, tag, price, 0, true)
		}
		return nil, nil
	}
	ids, err := c.buy(code, price, qty, tag, flag)
	if err != nil {
		return ids, err
	}
	c.withStats(func(s *hft.Stats) { s.BuyCalls++ })
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_buy", code, qty, tag, price, 0, false)
	}
	return ids, nil
}

func (c *hftCtxImpl) Sell(code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	if err := c.validateOrder("hft_sell", code, price, qty); err != nil {
		return nil, err
	}
	if c.mode == cta.ModeOnlineReadOnly {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_sell", code, qty, tag, price, 0, true)
		}
		return nil, nil
	}
	ids, err := c.sell(code, price, qty, tag, flag)
	if err != nil {
		return ids, err
	}
	c.withStats(func(s *hft.Stats) { s.SellCalls++ })
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_sell", code, qty, tag, price, 0, false)
	}
	return ids, nil
}

func (c *hftCtxImpl) Cancel(localID uint32) bool {
	if c.isAborted() {
		return false
	}
	if c.mode == cta.ModeOnlineReadOnly {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_cancel", fmt.Sprintf("%d", localID), 0, "", 0, 0, true)
		}
		return false
	}
	ok := c.cancel(localID)
	if ok {
		c.withStats(func(s *hft.Stats) { s.CancelCalls++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_cancel", fmt.Sprintf("%d", localID), 0, "", 0, 0, false)
		}
	}
	return ok
}

func (c *hftCtxImpl) CancelAll(code string, isBuy bool) ([]uint32, error) {
	if c.isAborted() {
		return nil, ErrHostAborted
	}
	if c.mode == cta.ModeOnlineReadOnly {
		c.withStats(func(s *hft.Stats) { s.ReadOnlyBlockedWrites++ })
		if c.onAudit != nil {
			c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_cancel_all", code, 0, fmt.Sprintf("isBuy=%v", isBuy), 0, 0, true)
		}
		return nil, nil
	}
	ids, err := c.cancelAll(code, isBuy)
	if err != nil {
		return ids, err
	}
	c.withStats(func(s *hft.Stats) { s.CancelCalls++ })
	if c.onAudit != nil {
		c.onAudit(c.mode, c.getDate(), c.getTime(), "hft_cancel_all", code, 0, fmt.Sprintf("isBuy=%v", isBuy), 0, 0, false)
	}
	return ids, nil
}

func writeHFTBacktestConfig(cfg HFTBacktestConfig, path string) error {
	basefiles := map[string]string{
		"commodity": cfg.CommodityFile,
		"contract":  cfg.ContractFile,
		"session":   cfg.SessionFile,
		"holiday":   cfg.HolidayFile,
	}
	if cfg.HotFile != "" {
		basefiles["hot"] = cfg.HotFile
	}
	mode := cfg.ReplayerMode
	if mode == "" {
		mode = "wtp"
	}
	doc := map[string]interface{}{
		"env": map[string]string{"mocker": "hft"},
		"replayer": map[string]interface{}{
			"basefiles": basefiles,
			"fees":      cfg.FeesFile,
			"mode":      mode,
			"path":      cfg.StorageDir,
			"store":     map[string]string{"path": cfg.StorageDir},
			"tick":      true,
			"stime":     cfg.StartTime,
			"etime":     cfg.EndTime,
		},
	}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0o644)
}

// RunHFTBacktest runs a synchronous tick/L2 HFT backtest on WtBtPorter.
func RunHFTBacktest(be porter.HFTBacktestBackend, cfg HFTBacktestConfig, stra hft.Strategy) (HFTBacktestResult, error) {
	if be == nil || stra == nil {
		return HFTBacktestResult{}, errors.New("nil backend or strategy")
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return HFTBacktestResult{}, errors.New("empty OutDir")
	}
	var err error
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return HFTBacktestResult{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile, &cfg.HotFile,
	); err != nil {
		return HFTBacktestResult{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return HFTBacktestResult{}, err
		}
	}
	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return HFTBacktestResult{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return HFTBacktestResult{}, err
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return HFTBacktestResult{}, err
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}
	wtCfg := filepath.Join(absOut, "configbt.json")
	if err := writeHFTBacktestConfig(cfg, wtCfg); err != nil {
		return HFTBacktestResult{}, err
	}
	logCfg := cfg.LogConfigPath
	if logCfg == "" {
		logCfg = filepath.Join(absOut, "logcfgbt.yaml")
		if err := os.WriteFile(logCfg, []byte(defaultLogCfgYAML), 0o644); err != nil {
			return HFTBacktestResult{}, err
		}
	}
	if err := be.Load(cfg.LibraryPath); err != nil {
		return HFTBacktestResult{}, err
	}
	defer be.Close()

	var (
		mu       sync.Mutex
		firstErr error
		stats    hft.Stats
		ctxs     = make(map[uint64]*hftCtxImpl)
	)
	recErr := func(e error) {
		if e == nil {
			return
		}
		mu.Lock()
		if firstErr == nil {
			firstErr = e
		}
		mu.Unlock()
	}
	aborted := func() bool {
		mu.Lock()
		defer mu.Unlock()
		return firstErr != nil
	}
	getCtx := func(h uint64) *hftCtxImpl {
		mu.Lock()
		defer mu.Unlock()
		if c, ok := ctxs[h]; ok {
			return c
		}
		c := &hftCtxImpl{
			handle:    h,
			mode:      cta.ModeBacktest,
			subTicks:  func(s string) error { return be.HFTSubTicks(h, s) },
			subOrdQue: func(s string) error { return be.HFTSubOrdQue(h, s) },
			subOrdDtl: func(s string) error { return be.HFTSubOrdDtl(h, s) },
			subTrans:  func(s string) error { return be.HFTSubTrans(h, s) },
			getBars:   func(s, p string, n uint32) ([]cta.Bar, error) { return be.HFTGetBars(h, s, p, n) },
			getTicks:  func(s string, n uint32) ([]cta.Tick, error) { return be.HFTGetTicks(h, s, n) },
			getOrdQue: func(s string, n uint32) ([]cta.OrdQue, error) { return be.HFTGetOrdQue(h, s, n) },
			getOrdDtl: func(s string, n uint32) ([]cta.OrdDtl, error) { return be.HFTGetOrdDtl(h, s, n) },
			getTrans:  func(s string, n uint32) ([]cta.Trans, error) { return be.HFTGetTrans(h, s, n) },
			getPos:    func(s string, v bool) float64 { return be.HFTGetPosition(h, s, v) },
			getProfit: func(s string) float64 { return be.HFTGetPositionProfit(h, s) },
			getAvgPx:  func(s string) float64 { return be.HFTGetPositionAvgPx(h, s) },
			getUndone: func(s string) float64 { return be.HFTGetUndone(h, s) },
			getPrice:  be.HFTGetPrice,
			getDate:   be.HFTGetDate,
			getTime:   be.HFTGetTime,
			getSecs:   be.HFTGetSecs,
			buy:       func(s string, pr, q float64, t string, f int) ([]uint32, error) { return be.HFTBuy(h, s, pr, q, t, f) },
			sell:      func(s string, pr, q float64, t string, f int) ([]uint32, error) { return be.HFTSell(h, s, pr, q, t, f) },
			cancel:    func(id uint32) bool { return be.HFTCancel(h, id) },
			cancelAll: func(s string, b bool) ([]uint32, error) { return be.HFTCancelAll(h, s, b) },
			logText:   func(l cta.LogLevel, m string) { be.HFTLogText(h, l, m) },
			loadUD:    func(k, d string) string { return be.HFTLoadUserData(h, k, d) },
			saveUD:    func(k, v string) { be.HFTSaveUserData(h, k, v) },
			statsMu:   &mu,
			stats:     &stats,
			rules:     cfg.CommodityRules,
			aborted:   aborted,
		}
		ctxs[h] = c
		return c
	}

	cb := porter.Callbacks{
		OnEvent: func(evtID, _, _ uint32) {
			if evtID == porter.EventBacktestEnd {
				mu.Lock()
				stats.BacktestEndReceived = true
				mu.Unlock()
			}
		},
		OnPanic: recErr,
		OnInit: func(h uint64) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.InitCalls++
			mu.Unlock()
			recErr(stra.OnInit(getCtx(h)))
		},
		OnSessionEvent: func(h uint64, d uint32, isBegin bool) {
			if isBegin {
				if aborted() {
					mu.Lock()
					stats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				mu.Lock()
				stats.SessionBeginCalls++
				mu.Unlock()
				recErr(stra.OnSessionBegin(getCtx(h), d))
			} else {
				mu.Lock()
				stats.SessionEndCalls++
				mu.Unlock()
				if aborted() {
					mu.Lock()
					stats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				recErr(stra.OnSessionEnd(getCtx(h), d))
			}
		},
		OnTick: func(h uint64, code string, tick cta.Tick) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.TickEvents++
			mu.Unlock()
			recErr(stra.OnTick(getCtx(h), code, tick))
		},
		OnBar: func(h uint64, code, period string, bar cta.Bar) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.BarEvents++
			mu.Unlock()
			recErr(stra.OnBar(getCtx(h), code, period, bar))
		},
		OnHftChannel: func(h uint64, trader string, evtID uint32) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			if evtID == porter.ChnlEventReady {
				mu.Lock()
				stats.ChannelReadyEvents++
				mu.Unlock()
				recErr(stra.OnChannelReady(getCtx(h), trader))
			} else {
				mu.Lock()
				stats.ChannelLostEvents++
				mu.Unlock()
				recErr(stra.OnChannelLost(getCtx(h), trader))
			}
		},
		OnHftEntrust: func(h uint64, lid uint32, code string, ok bool, msg, tag string) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.EntrustEvents++
			mu.Unlock()
			recErr(stra.OnEntrust(getCtx(h), lid, code, ok, msg, tag))
		},
		OnHftOrder: func(h uint64, lid uint32, code string, isBuy bool, tq, lq, px float64, cnl bool, tag string) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.OrderEvents++
			mu.Unlock()
			recErr(stra.OnOrder(getCtx(h), lid, code, isBuy, tq, lq, px, cnl, tag))
		},
		OnHftTrade: func(h uint64, lid uint32, code string, isBuy bool, vol, px float64, tag string) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.TradeEvents++
			mu.Unlock()
			recErr(stra.OnTrade(getCtx(h), lid, code, isBuy, vol, px, tag))
		},
		OnOrdQue: func(h uint64, code string, q cta.OrdQue) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.OrdQueEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnOrdQue(getCtx(h), code, q))
			}
		},
		OnOrdDtl: func(h uint64, code string, d cta.OrdDtl) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.OrdDtlEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnOrdDtl(getCtx(h), code, d))
			}
		},
		OnTrans: func(h uint64, code string, x cta.Trans) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.TransEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnTrans(getCtx(h), code, x))
			}
		},
	}

	if err := be.RegisterHFTCallbacks(cb); err != nil {
		return HFTBacktestResult{}, err
	}
	if err := be.InitBacktest(logCfg, true, absOut); err != nil {
		return HFTBacktestResult{}, err
	}
	btReleased := false
	defer func() {
		if !btReleased {
			btReleased = true
			_ = be.ReleaseBacktest()
		}
	}()
	if err := be.ConfigBacktest(wtCfg, true); err != nil {
		return HFTBacktestResult{}, err
	}
	if err := be.SetTimeRange(cfg.StartTime, cfg.EndTime); err != nil {
		return HFTBacktestResult{}, err
	}
	if err := be.EnableTick(true); err != nil {
		return HFTBacktestResult{}, err
	}
	h, err := be.InitHFTMocker(stra.Name(), cfg.Hook)
	if err != nil {
		return HFTBacktestResult{}, err
	}
	getCtx(h)

	runErr := be.RunBacktest(true, false)
	btReleased = true
	relErr := be.ReleaseBacktest()
	mu.Lock()
	finalStats := stats
	finalFirstErr := firstErr
	mu.Unlock()
	res := HFTBacktestResult{
		PorterVersion: be.Version(),
		StrategyName:  stra.Name(),
		Handle:        h,
		Stats:         finalStats,
		OutDir:        absOut,
		StrategyOut:   filepath.Join(absOut, stra.Name()),
	}
	if runErr != nil {
		return res, runErr
	}
	if finalFirstErr != nil {
		return res, finalFirstErr
	}
	if relErr != nil {
		return res, relErr
	}
	if !finalStats.BacktestEndReceived {
		return res, fmt.Errorf("HFT backtest returned without EVENT_BACKTEST_END")
	}
	if !cfg.AllowEmptySchedule && finalStats.TickEvents == 0 {
		return res, fmt.Errorf("no tick events delivered to HFT strategy (missing tick DSB or empty replay window): init_calls=%d backtest_end=%v",
			finalStats.InitCalls, finalStats.BacktestEndReceived)
	}
	return res, nil
}
