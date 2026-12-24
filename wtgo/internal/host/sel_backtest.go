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
	"wondertrader/wtgo/pkg/sel"
)

// SELBacktestConfig configures one synchronous SEL scheduled cross-sectional backtest on WtBtPorter.
type SELBacktestConfig struct {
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
	StartTime       uint64 `json:"stime"`
	EndTime         uint64 `json:"etime"`
	Date            uint32 `json:"date"`
	Time            uint32 `json:"time"`
	Period          string `json:"period"` // "d", "w", "m", "y"
	TrdTpl          string `json:"trdtpl"`
	Session         string `json:"session"`
	Slippage           int32                        `json:"slippage"`
	RatioSlippage      bool                         `json:"ratio_slippage"`
	AllowEmptySchedule bool                         `json:"allow_empty_schedule,omitempty"`
	SkipManifestChk    bool                         `json:"skip_manifest_check,omitempty"`
	CommodityRules     map[string]cta.CommodityRule `json:"-"`
}

// SELBacktestResult summarizes an SEL backtest run.
type SELBacktestResult struct {
	PorterVersion string    `json:"porter_version"`
	StrategyName  string    `json:"strategy_name"`
	Handle        uint64    `json:"handle"`
	Stats         sel.Stats `json:"stats"`
	OutDir        string    `json:"out_dir"`
	StrategyOut   string    `json:"strategy_out"`
}

type selWriteIntent struct {
	code string
	qty  float64
	tag  string
}

type selCtxImpl struct {
	mu            sync.Mutex
	inCalculate   bool
	pendingWrites []selWriteIntent

	handle   uint64
	mode     cta.RunMode
	subTicks func(string) error
	getBars  func(string, string, uint32) ([]cta.Bar, error)
	getTicks func(string, uint32) ([]cta.Tick, error)
	getPos   func(string, bool, string) float64
	getAll   func() map[string]float64
	setPos   func(string, float64, string) error
	getPx    func(string) float64
	getDayPx func(string, int) float64
	getFund  func(int) float64
	getDate  func() uint32
	getTime  func() uint32
	getTDate func() uint32
	logText  func(cta.LogLevel, string)
	loadUD   func(string, string) string
	saveUD   func(string, string)
	statsMu  *sync.Mutex
	stats    *sel.Stats
	rules    map[string]cta.CommodityRule
	aborted  func() bool
	onAudit  auditWriterFunc
}

func (c *selCtxImpl) withStats(fn func(*sel.Stats)) {
	if c.stats == nil {
		return
	}
	if c.statsMu != nil {
		c.statsMu.Lock()
		defer c.statsMu.Unlock()
	}
	fn(c.stats)
}

func (c *selCtxImpl) Handle() uint64                                    { return c.handle }
func (c *selCtxImpl) Mode() cta.RunMode                                 { return c.mode }
func (c *selCtxImpl) SubTicks(code string) error                        { return c.subTicks(code) }
func (c *selCtxImpl) GetBars(code, p string, n uint32) ([]cta.Bar, error) { return c.getBars(code, p, n) }
func (c *selCtxImpl) GetTicks(code string, n uint32) ([]cta.Tick, error)  { return c.getTicks(code, n) }
func (c *selCtxImpl) GetPosition(code string, v bool, tag string) float64 { return c.getPos(code, v, tag) }
func (c *selCtxImpl) GetAllPositions() map[string]float64               { return c.getAll() }
func (c *selCtxImpl) GetPrice(code string) float64                      { return c.getPx(code) }
func (c *selCtxImpl) GetDayPrice(code string, f int) float64            { return c.getDayPx(code, f) }
func (c *selCtxImpl) GetFundData(f int) float64                         { return c.getFund(f) }
func (c *selCtxImpl) GetDate() uint32                                   { return c.getDate() }
func (c *selCtxImpl) GetTime() uint32                                   { return c.getTime() }
func (c *selCtxImpl) GetTradingDate() uint32                            { return c.getTDate() }
func (c *selCtxImpl) Log(l cta.LogLevel, m string)                      { c.logText(l, m) }
func (c *selCtxImpl) LoadUserData(k, d string) string                   { return c.loadUD(k, d) }
func (c *selCtxImpl) SaveUserData(k, v string)                          { c.saveUD(k, v) }

func (c *selCtxImpl) SetPosition(code string, qty float64, tag string) error {
	if c.aborted != nil && c.aborted() {
		return ErrHostAborted
	}
	c.mu.Lock()
	inCalc := c.inCalculate
	c.mu.Unlock()
	if !inCalc {
		return fmt.Errorf("%w: %s -> %v", ErrWriteOutsideCalculate, code, qty)
	}
	sym, _, err := cta.ParseStdCode(code)
	if err != nil {
		return err
	}
	if math.IsNaN(qty) || math.IsInf(qty, 0) {
		return fmt.Errorf("invalid target qty %v for %s", qty, code)
	}
	if rule, ok := lookupRule(c.rules, sym); ok {
		if rule.LongOnly && qty < 0 {
			return fmt.Errorf("short position %v disallowed on long-only symbol %s", qty, code)
		}
		if rule.MinLots > 0 && qty != 0 {
			rounded := math.Round(qty)
			if math.Abs(qty-rounded) > 1e-6 || int64(math.Abs(rounded))%int64(rule.MinLots) != 0 {
				return fmt.Errorf("target qty %v not aligned to minLots=%d for %s", qty, rule.MinLots, code)
			}
		}
	}
	c.mu.Lock()
	c.pendingWrites = append(c.pendingWrites, selWriteIntent{
		code: code,
		qty:  qty,
		tag:  tag,
	})
	c.mu.Unlock()
	return nil
}

func (c *selCtxImpl) handleCalculate(stra sel.Strategy, d, t uint32) error {
	c.mu.Lock()
	c.inCalculate = true
	c.pendingWrites = c.pendingWrites[:0]
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		c.inCalculate = false
		c.pendingWrites = c.pendingWrites[:0]
		c.mu.Unlock()
	}()

	calcErr := stra.OnCalculate(c, d, t)

	c.mu.Lock()
	intents := make([]selWriteIntent, len(c.pendingWrites))
	copy(intents, c.pendingWrites)
	c.pendingWrites = c.pendingWrites[:0]
	c.mu.Unlock()

	if calcErr != nil {
		return calcErr
	}
	if c.aborted != nil && c.aborted() {
		return nil
	}

	for _, it := range intents {
		if c.aborted != nil && c.aborted() {
			break
		}
		if c.mode == cta.ModeOnlineReadOnly {
			c.withStats(func(s *sel.Stats) { s.ReadOnlyBlockedWrites++ })
			if c.onAudit != nil {
				c.onAudit(c.mode, d, t, "sel_set_position", it.code, it.qty, it.tag, 0, 0, true)
			}
			continue
		}
		if err := c.setPos(it.code, it.qty, it.tag); err != nil {
			return err
		}
		if c.onAudit != nil {
			c.onAudit(c.mode, d, t, "sel_set_position", it.code, it.qty, it.tag, 0, 0, false)
		}
		c.withStats(func(s *sel.Stats) { s.TargetSubmissions++ })
	}
	return nil
}

func writeSELBacktestConfig(cfg SELBacktestConfig, path string) error {
	doc := map[string]interface{}{
		"env": map[string]string{"mocker": "sel"},
		"replayer": map[string]interface{}{
			"basefiles": map[string]string{
				"commodity": cfg.CommodityFile,
				"contract":  cfg.ContractFile,
				"session":   cfg.SessionFile,
				"holiday":   cfg.HolidayFile,
			},
			"fees":  cfg.FeesFile,
			"mode":  "wtp",
			"path":  cfg.StorageDir,
			"store": map[string]string{"path": cfg.StorageDir},
			"tick":  false,
			"stime": cfg.StartTime,
			"etime": cfg.EndTime,
		},
	}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0o644)
}

// RunSELBacktest runs a synchronous scheduled SEL backtest on WtBtPorter.
func RunSELBacktest(be porter.SELBacktestBackend, cfg SELBacktestConfig, stra sel.Strategy) (SELBacktestResult, error) {
	if be == nil || stra == nil {
		return SELBacktestResult{}, errors.New("nil backend or strategy")
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return SELBacktestResult{}, errors.New("empty OutDir")
	}
	var err error
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return SELBacktestResult{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile,
	); err != nil {
		return SELBacktestResult{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return SELBacktestResult{}, err
		}
	}
	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return SELBacktestResult{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return SELBacktestResult{}, err
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return SELBacktestResult{}, err
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}
	wtCfg := filepath.Join(absOut, "configbt.json")
	if err := writeSELBacktestConfig(cfg, wtCfg); err != nil {
		return SELBacktestResult{}, err
	}
	logCfg := cfg.LogConfigPath
	if logCfg == "" {
		logCfg = filepath.Join(absOut, "logcfgbt.yaml")
		if err := os.WriteFile(logCfg, []byte(defaultLogCfgYAML), 0o644); err != nil {
			return SELBacktestResult{}, err
		}
	}
	if err := be.Load(cfg.LibraryPath); err != nil {
		return SELBacktestResult{}, err
	}
	defer be.Close()

	var (
		mu       sync.Mutex
		firstErr error
		stats    sel.Stats
		ctxs     = make(map[uint64]*selCtxImpl)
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
	getCtx := func(h uint64) *selCtxImpl {
		mu.Lock()
		defer mu.Unlock()
		if c, ok := ctxs[h]; ok {
			return c
		}
		c := &selCtxImpl{
			handle:   h,
			mode:     cta.ModeBacktest,
			subTicks: func(s string) error { return be.SELSubTicks(h, s) },
			getBars:  func(s, p string, n uint32) ([]cta.Bar, error) { return be.SELGetBars(h, s, p, n) },
			getTicks: func(s string, n uint32) ([]cta.Tick, error) { return be.SELGetTicks(h, s, n) },
			getPos:   func(s string, v bool, t string) float64 { return be.SELGetPosition(h, s, v, t) },
			getAll:   func() map[string]float64 { return be.SELGetAllPositions(h) },
			setPos:   func(s string, q float64, t string) error { return be.SELSetPosition(h, s, q, t) },
			getPx:    be.SELGetPrice,
			getDayPx: be.SELGetDayPrice,
			getFund:  func(f int) float64 { return be.SELGetFundData(h, f) },
			getDate:  be.SELGetDate,
			getTime:  be.SELGetTime,
			getTDate: be.SELGetTradingDate,
			logText:  func(l cta.LogLevel, m string) { be.SELLogText(h, l, m) },
			loadUD:   func(k, d string) string { return be.SELLoadUserData(h, k, d) },
			saveUD:   func(k, v string) { be.SELSaveUserData(h, k, v) },
			statsMu:  &mu,
			stats:    &stats,
			rules:    cfg.CommodityRules,
			aborted:  aborted,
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
		OnTick: func(h uint64, code string, tk cta.Tick) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.TickEvents++
			mu.Unlock()
			recErr(stra.OnTick(getCtx(h), code, tk))
		},
		OnBar: func(h uint64, code, p string, b cta.Bar) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.BarEvents++
			mu.Unlock()
			recErr(stra.OnBar(getCtx(h), code, p, b))
		},
		OnCalculate: func(h uint64, d, t uint32) {
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.CalcCalls++
			mu.Unlock()
			recErr(getCtx(h).handleCalculate(stra, d, t))
		},
	}

	if err := be.RegisterSELCallbacks(cb); err != nil {
		return SELBacktestResult{}, err
	}
	if err := be.InitBacktest(logCfg, true, absOut); err != nil {
		return SELBacktestResult{}, err
	}
	btReleased := false
	defer func() {
		if !btReleased {
			btReleased = true
			_ = be.ReleaseBacktest()
		}
	}()
	if err := be.ConfigBacktest(wtCfg, true); err != nil {
		return SELBacktestResult{}, err
	}
	if err := be.SetTimeRange(cfg.StartTime, cfg.EndTime); err != nil {
		return SELBacktestResult{}, err
	}
	if err := be.EnableTick(false); err != nil {
		return SELBacktestResult{}, err
	}
	period := cfg.Period
	if period == "" {
		period = "d"
	}
	trdtpl := cfg.TrdTpl
	if trdtpl == "" {
		trdtpl = "CHINA"
	}
	sess := cfg.Session
	if sess == "" {
		sess = "TRADING"
	}
	tm := cfg.Time
	if tm == 0 {
		tm = 1500
	}
	h, err := be.InitSELMocker(stra.Name(), cfg.Date, tm, period, trdtpl, sess, cfg.Slippage, cfg.RatioSlippage)
	if err != nil {
		return SELBacktestResult{}, err
	}
	getCtx(h)
	runErr := be.RunBacktest(true, false)
	btReleased = true
	relErr := be.ReleaseBacktest()
	mu.Lock()
	finalStats := stats
	finalFirstErr := firstErr
	mu.Unlock()
	res := SELBacktestResult{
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
		return res, fmt.Errorf("SEL backtest returned without EVENT_BACKTEST_END")
	}
	if !cfg.AllowEmptySchedule && finalStats.CalcCalls == 0 {
		return res, fmt.Errorf("no scheduled calculations executed in SEL strategy (missing bars or empty task window): init_calls=%d backtest_end=%v",
			finalStats.InitCalls, finalStats.BacktestEndReceived)
	}
	return res, nil
}
