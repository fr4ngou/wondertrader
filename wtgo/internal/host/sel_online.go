package host

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/sel"
)

// SELOnlineConfig configures WtPorter online SEL runtime (readonly or local ExtExecuter sim).
type SELOnlineConfig struct {
	LibraryPath     string     `json:"library_path"`
	RuntimeDir      string     `json:"runtime_dir"`
	OutDir          string     `json:"out_dir"`
	LogConfigPath   string     `json:"log_config_path"`
	StorageDir      string     `json:"storage_dir"`
	CommodityFile   string     `json:"commodity_file"`
	ContractFile    string     `json:"contract_file"`
	SessionFile     string     `json:"session_file"`
	HolidayFile     string     `json:"holiday_file"`
	FeesFile        string     `json:"fees_file"`
	SessionName     string     `json:"session_name,omitempty"`
	Mode            string     `json:"mode"` // "readonly" or "sim"
	Date            uint32     `json:"date"`
	Time            uint32     `json:"time"`
	Period          string     `json:"period"`
	TrdTpl          string     `json:"trdtpl"`
	Slippage        int32      `json:"slippage"`
	UseExtParser    bool       `json:"use_ext_parser"`
	UseExtExecuter  bool       `json:"use_ext_executer"`
	ParserID        string     `json:"parser_id,omitempty"`
	ExecuterID      string     `json:"executer_id,omitempty"`
	StopRequestFile string     `json:"stop_request_file,omitempty"`
	StatusFile      string     `json:"status_file,omitempty"`
	MaxRunSeconds   int        `json:"max_run_seconds"`
	ReplayTicks     []cta.Tick `json:"replay_ticks,omitempty"`
	SkipManifestChk bool                         `json:"skip_manifest_check,omitempty"`
	RawTraderModule string                       `json:"trader_module,omitempty"`
	CommodityRules  map[string]cta.CommodityRule `json:"-"`
}

// SELOnlineStatus is written to status.json.
type SELOnlineStatus struct {
	State         string    `json:"state"`
	Mode          string    `json:"mode"`
	StrategyName  string    `json:"strategy_name"`
	PorterVersion string    `json:"porter_version"`
	PID           int       `json:"pid"`
	UpdatedAt     string    `json:"updated_at"`
	StopRequested bool      `json:"stop_requested"`
	Stats         sel.Stats `json:"stats"`
	Error         string    `json:"error,omitempty"`
}

// RunOnlineSEL runs an online SEL strategy on WtPorter in readonly or local ExtExecuter sim mode.
func RunOnlineSEL(rt porter.OnlineBackend, cfg SELOnlineConfig, stra sel.Strategy) (SELOnlineStatus, error) {
	if rt == nil || stra == nil {
		return SELOnlineStatus{}, errors.New("nil backend or strategy")
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return SELOnlineStatus{}, errors.New("empty OutDir")
	}
	mode, err := validateOnlineMode(OnlineCTAConfig{Mode: cfg.Mode, RawTraderModule: cfg.RawTraderModule})
	if err != nil {
		return SELOnlineStatus{}, err
	}
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return SELOnlineStatus{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile,
		&cfg.StopRequestFile, &cfg.StatusFile,
	); err != nil {
		return SELOnlineStatus{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return SELOnlineStatus{}, err
		}
	}
	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return SELOnlineStatus{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return SELOnlineStatus{}, err
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return SELOnlineStatus{}, err
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}
	statusPath := cfg.StatusFile
	if statusPath == "" {
		statusPath = filepath.Join(absOut, "status.json")
	}
	stopPath := cfg.StopRequestFile
	if stopPath == "" {
		stopPath = filepath.Join(absOut, "stop-request.json")
	}
	auditPath := filepath.Join(absOut, "audit_signals.jsonl")
	actPolicy := filepath.Join(absOut, "actpolicy.yaml")
	_ = os.WriteFile(actPolicy, []byte(defaultActionPolicyYAML), 0o644)

	sessName := detectSessionName(cfg.SessionFile, cfg.SessionName)
	doc := map[string]interface{}{
		"basefiles": map[string]string{
			"commodity": cfg.CommodityFile,
			"contract":  cfg.ContractFile,
			"session":   cfg.SessionFile,
			"holiday":   cfg.HolidayFile,
		},
		"data": map[string]interface{}{
			"store": map[string]interface{}{"module": "WtDataStorage", "path": cfg.StorageDir},
		},
		"env": map[string]interface{}{
			"name":    "sel",
			"mode":    "product",
			"product": map[string]interface{}{"session": sessName},
			"fees":    cfg.FeesFile,
			"riskmon": map[string]interface{}{"active": false},
		},
		"parsers":   []interface{}{},
		"executers": []interface{}{},
		"bspolicy":  actPolicy,
	}
	wtCfg := filepath.Join(absOut, "config.json")
	if b, merr := json.MarshalIndent(doc, "", "  "); merr != nil {
		return SELOnlineStatus{}, merr
	} else if werr := os.WriteFile(wtCfg, b, 0o644); werr != nil {
		return SELOnlineStatus{}, werr
	}
	logArg := "logcfg.yaml"
	if cfg.LogConfigPath != "" {
		if rel, rerr := filepath.Rel(absOut, cfg.LogConfigPath); rerr == nil {
			logArg = rel
		} else {
			logArg = cfg.LogConfigPath
		}
	} else {
		_ = os.WriteFile(filepath.Join(absOut, logArg), []byte(defaultLogCfgYAML), 0o644)
	}

	if err := rt.Load(cfg.LibraryPath); err != nil {
		return SELOnlineStatus{}, err
	}
	var (
		porterInited bool
		released     bool
		gate         cbGate
	)
	cleanup := func() {
		gate.stopAndDrain()
		if porterInited && !released {
			released = true
			_ = rt.ReleasePorter()
		}
		_ = rt.Close()
	}
	defer cleanup()

	var (
		mu       sync.Mutex
		firstErr error
		stats    sel.Stats
		ctxs     = make(map[uint64]*selCtxImpl)
	)
	recErr := func(e error) {
		if e == nil || (gate.isStopping() && errors.Is(e, ErrHostAborted)) {
			return
		}
		mu.Lock()
		if firstErr == nil {
			firstErr = e
		}
		mu.Unlock()
	}
	aborted := func() bool {
		if gate.isStopping() {
			return true
		}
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
			mode:     mode,
			subTicks: func(s string) error { return rt.SELSubTicks(h, s) },
			getBars:  func(s, p string, n uint32) ([]cta.Bar, error) { return rt.SELGetBars(h, s, p, n) },
			getTicks: func(s string, n uint32) ([]cta.Tick, error) { return rt.SELGetTicks(h, s, n) },
			getPos:   func(s string, v bool, t string) float64 { return rt.SELGetPosition(h, s, v, t) },
			getAll:   func() map[string]float64 { return rt.SELGetAllPositions(h) },
			setPos:   func(s string, q float64, t string) error { return rt.SELSetPosition(h, s, q, t) },
			getPx:    rt.SELGetPrice,
			getDayPx: rt.SELGetDayPrice,
			getFund:  func(f int) float64 { return rt.SELGetFundData(h, f) },
			getDate:  rt.SELGetDate,
			getTime:  rt.SELGetTime,
			getTDate: rt.SELGetTradingDate,
			logText:  func(l cta.LogLevel, m string) { rt.SELLogText(h, l, m) },
			loadUD:   func(k, d string) string { return rt.SELLoadUserData(h, k, d) },
			saveUD:   func(k, v string) { rt.SELSaveUserData(h, k, v) },
			statsMu:  &mu,
			stats:    &stats,
			rules:    cfg.CommodityRules,
			aborted:  aborted,
			onAudit: func(m cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
				appendJSONL(auditPath, map[string]interface{}{
					"time": time.Now().Format(time.RFC3339Nano), "mode": m.String(),
					"date": d, "hm": t, "op": op, "code": code, "qty": qty, "tag": tag, "blocked": blocked,
				})
			},
		}
		ctxs[h] = c
		return c
	}

	cb := porter.Callbacks{
		OnEvent: func(evtID, _, _ uint32) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if evtID == porter.EventEngineInit {
				mu.Lock()
				stats.EngineInitEvents++
				mu.Unlock()
			}
		},
		OnPanic: recErr,
		OnInit: func(h uint64) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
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
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if aborted() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			if isBegin {
				mu.Lock()
				stats.SessionBeginCalls++
				mu.Unlock()
				recErr(stra.OnSessionBegin(getCtx(h), d))
			} else {
				mu.Lock()
				stats.SessionEndCalls++
				mu.Unlock()
				recErr(stra.OnSessionEnd(getCtx(h), d))
			}
		},
		OnTick: func(h uint64, code string, tk cta.Tick) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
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
			if !gate.enter() {
				return
			}
			defer gate.leave()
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
			if !gate.enter() {
				return
			}
			defer gate.leave()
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
		OnParserEvent: func(uint32, string) {},
		OnParserSub:   func(string, string, bool) {},
		OnExecInit:    func(string) {},
		OnExecCmd:     func(string, string, float64) {},
	}
	if err := rt.RegisterSELCallbacks(cb); err != nil {
		return SELOnlineStatus{}, err
	}
	if cfg.UseExtParser {
		if err := rt.RegisterParserCallbacks(cb); err != nil {
			return SELOnlineStatus{}, err
		}
	}
	if cfg.UseExtExecuter && mode == cta.ModeOnlineSim {
		if err := rt.RegisterExecCallbacks(cb); err != nil {
			return SELOnlineStatus{}, err
		}
	}
	if err := rt.InitPorter(logArg, true, absOut); err != nil {
		return SELOnlineStatus{}, err
	}
	porterInited = true
	if err := rt.ConfigPorter(wtCfg, true); err != nil {
		return SELOnlineStatus{}, err
	}
	if cfg.UseExtParser {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_sel"
		}
		if !rt.CreateExtParser(pid) {
			return SELOnlineStatus{}, fmt.Errorf("create_ext_parser(%s) failed", pid)
		}
	}
	if cfg.UseExtExecuter && mode == cta.ModeOnlineSim {
		eid := cfg.ExecuterID
		if eid == "" {
			eid = "ext_exec_sel"
		}
		if !rt.CreateExtExecuter(eid) {
			return SELOnlineStatus{}, fmt.Errorf("create_ext_executer(%s) failed", eid)
		}
	}
	period := cfg.Period
	if period == "" {
		period = "d"
	}
	trdtpl := cfg.TrdTpl
	if trdtpl == "" {
		trdtpl = "CHINA"
	}
	tm := cfg.Time
	if tm == 0 {
		tm = 1500
	}
	h, err := rt.CreateSELContext(stra.Name(), cfg.Date, tm, period, trdtpl, sessName, cfg.Slippage)
	if err != nil {
		return SELOnlineStatus{}, err
	}
	getCtx(h)
	if err := rt.RunPorter(true); err != nil {
		return SELOnlineStatus{}, err
	}
	if cfg.UseExtParser && len(cfg.ReplayTicks) > 0 {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_sel"
		}
		time.Sleep(50 * time.Millisecond)
		for _, tk := range cfg.ReplayTicks {
			_ = rt.ParserPushQuote(pid, tk, 1)
			time.Sleep(50 * time.Millisecond)
		}
	}

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	defer signal.Stop(sigCh)
	maxWait := cfg.MaxRunSeconds
	if maxWait <= 0 {
		maxWait = 1
	}
	deadline := time.Now().Add(time.Duration(maxWait) * time.Second)
	for {
		if _, serr := os.Stat(stopPath); serr == nil || time.Now().After(deadline) {
			break
		}
		select {
		case <-sigCh:
			goto done
		case <-time.After(100 * time.Millisecond):
		}
	}
done:
	gate.stopAndDrain()
	mu.Lock()
	finalErr := firstErr
	st := SELOnlineStatus{
		State: "stopped", Mode: mode.String(), StrategyName: stra.Name(),
		PorterVersion: rt.Version(), PID: os.Getpid(),
		UpdatedAt: time.Now().Format(time.RFC3339Nano), StopRequested: true, Stats: stats,
	}
	if finalErr != nil {
		st.State = "error"
		st.Error = finalErr.Error()
	}
	mu.Unlock()
	if b, merr := json.MarshalIndent(st, "", "  "); merr == nil {
		_ = os.WriteFile(statusPath, b, 0o644)
	}
	return st, finalErr
}
