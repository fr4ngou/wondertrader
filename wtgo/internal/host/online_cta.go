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
	"sync/atomic"
	"syscall"
	"time"

	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

// OnlineCTAConfig configures WtPorter online CTA runtime (readonly or local sim only).
type OnlineCTAConfig struct {
	LibraryPath     string                       `json:"library_path"`
	RuntimeDir      string                       `json:"runtime_dir"`
	OutDir          string                       `json:"out_dir"`
	LogConfigPath   string                       `json:"log_config_path"`
	StorageDir      string                       `json:"storage_dir"`
	CommodityFile   string                       `json:"commodity_file"`
	ContractFile    string                       `json:"contract_file"`
	SessionFile     string                       `json:"session_file"`
	HolidayFile     string                       `json:"holiday_file"`
	FeesFile         string                       `json:"fees_file"`
	ActionPolicyFile string                       `json:"action_policy_file,omitempty"`
	SessionName      string                       `json:"session_name,omitempty"`
	Mode             string                       `json:"mode"` // "readonly" or "sim"
	Slippage        int32                        `json:"slippage"`
	UseExtParser    bool                         `json:"use_ext_parser"`
	UseExtExecuter  bool                         `json:"use_ext_executer"`
	ParserID        string                       `json:"parser_id"`
	ExecuterID      string                       `json:"executer_id"`
	StopRequestFile string                       `json:"stop_request_file"`
	StatusFile      string                       `json:"status_file"`
	MaxRunSeconds   int                          `json:"max_run_seconds"`
	ReplayTicks     []cta.Tick                   `json:"replay_ticks,omitempty"`
	SkipManifestChk bool                         `json:"skip_manifest_check,omitempty"`
	CommodityRules  map[string]cta.CommodityRule `json:"-"`
	// Reject non-sim trader libraries/modules (never connect to production QMT for write trading).
	RawTraderModule string `json:"trader_module,omitempty"`
}

// OnlineStatus is written periodically to status.json for CLI observability.
type OnlineStatus struct {
	State          string        `json:"state"`
	Mode           string        `json:"mode"`
	StrategyName   string        `json:"strategy_name"`
	PorterVersion  string        `json:"porter_version"`
	PID            int           `json:"pid"`
	UpdatedAt      string        `json:"updated_at"`
	StopRequested  bool          `json:"stop_requested"`
	ExecCommands   int           `json:"exec_commands"`
	LastExecCmd    string        `json:"last_exec_cmd,omitempty"`
	ParserSubs     []string      `json:"parser_subs,omitempty"`
	Stats          cta.HostStats `json:"stats"`
	Error          string        `json:"error,omitempty"`
}

// OnlineResult summarizes a completed online CTA session.
type OnlineResult struct {
	Status       OnlineStatus `json:"status"`
	AuditLogPath string       `json:"audit_log_path"`
	ExecLogPath  string       `json:"exec_log_path"`
	StatusPath   string       `json:"status_path"`
	OutDir       string       `json:"out_dir"`
}

type onlineCTABackendAdapter struct {
	rt porter.OnlineBackend
}

func (a *onlineCTABackendAdapter) Load(p string) error                 { return a.rt.Load(p) }
func (a *onlineCTABackendAdapter) Close() error                        { return a.rt.Close() }
func (a *onlineCTABackendAdapter) Version() string                     { return a.rt.Version() }
func (a *onlineCTABackendAdapter) GetRawStdCode(c string) string       { return a.rt.GetRawStdCode(c) }
func (a *onlineCTABackendAdapter) RegisterCallbacks(cb porter.Callbacks) error {
	return a.rt.RegisterCTACallbacks(cb)
}
func (a *onlineCTABackendAdapter) InitBacktest(string, bool, string) error { return nil }
func (a *onlineCTABackendAdapter) ConfigBacktest(string, bool) error       { return nil }
func (a *onlineCTABackendAdapter) SetTimeRange(uint64, uint64) error     { return nil }
func (a *onlineCTABackendAdapter) EnableTick(bool) error                 { return nil }
func (a *onlineCTABackendAdapter) InitCTAMocker(name string, slp int32, _, _, _, _ bool) (uint64, error) {
	return a.rt.CreateCTAContext(name, slp)
}
func (a *onlineCTABackendAdapter) RunBacktest(bool, bool) error { return a.rt.RunPorter(true) }
func (a *onlineCTABackendAdapter) ReleaseBacktest() error       { return a.rt.ReleasePorter() }
func (a *onlineCTABackendAdapter) GetBars(h uint64, c, p string, n uint32, m bool) ([]cta.Bar, error) {
	return a.rt.CTAGetBars(h, c, p, n, m)
}
func (a *onlineCTABackendAdapter) GetTicks(h uint64, c string, n uint32) ([]cta.Tick, error) {
	return a.rt.CTAGetTicks(h, c, n)
}
func (a *onlineCTABackendAdapter) GetPosition(h uint64, c string, v bool, t string) float64 {
	return a.rt.CTAGetPosition(h, c, v, t)
}
func (a *onlineCTABackendAdapter) GetAllPositions(h uint64) map[string]float64 {
	return a.rt.CTAGetAllPositions(h)
}
func (a *onlineCTABackendAdapter) GetPositionAvgPx(h uint64, c string) float64 {
	return a.rt.CTAGetPositionAvgPx(h, c)
}
func (a *onlineCTABackendAdapter) GetPositionProfit(h uint64, c string) float64 {
	return a.rt.CTAGetPositionProfit(h, c)
}
func (a *onlineCTABackendAdapter) GetDetailEnterTime(h uint64, c, t string) uint64 {
	return a.rt.CTAGetDetailEnterTime(h, c, t)
}
func (a *onlineCTABackendAdapter) GetDetailCost(h uint64, c, t string) float64 {
	return a.rt.CTAGetDetailCost(h, c, t)
}
func (a *onlineCTABackendAdapter) GetDetailProfit(h uint64, c, t string, f int) float64 {
	return a.rt.CTAGetDetailProfit(h, c, t, f)
}
func (a *onlineCTABackendAdapter) GetFirstEnterTime(h uint64, c string) uint64 {
	return a.rt.CTAGetFirstEnterTime(h, c)
}
func (a *onlineCTABackendAdapter) GetLastEnterTime(h uint64, c string) uint64 {
	return a.rt.CTAGetLastEnterTime(h, c)
}
func (a *onlineCTABackendAdapter) GetLastExitTime(h uint64, c string) uint64 {
	return a.rt.CTAGetLastExitTime(h, c)
}
func (a *onlineCTABackendAdapter) GetLastEnterPrice(h uint64, c string) float64 {
	return a.rt.CTAGetLastEnterPrice(h, c)
}
func (a *onlineCTABackendAdapter) GetLastEnterTag(h uint64, c string) string {
	return a.rt.CTAGetLastEnterTag(h, c)
}
func (a *onlineCTABackendAdapter) GetFundData(h uint64, f int) float64  { return a.rt.CTAGetFundData(h, f) }
func (a *onlineCTABackendAdapter) GetPrice(c string) float64            { return a.rt.CTAGetPrice(c) }
func (a *onlineCTABackendAdapter) GetDayPrice(c string, f int) float64  { return a.rt.CTAGetDayPrice(c, f) }
func (a *onlineCTABackendAdapter) GetDate() uint32                      { return a.rt.CTAGetDate() }
func (a *onlineCTABackendAdapter) GetTime() uint32                      { return a.rt.CTAGetTime() }
func (a *onlineCTABackendAdapter) GetTradingDate() uint32               { return a.rt.CTAGetTradingDate() }
func (a *onlineCTABackendAdapter) SetPosition(h uint64, c string, q float64, t string, lp, sp float64) error {
	return a.rt.CTASetPosition(h, c, q, t, lp, sp)
}
func (a *onlineCTABackendAdapter) EnterLong(h uint64, c string, q float64, t string, lp, sp float64) error {
	return a.rt.CTAEnterLong(h, c, q, t, lp, sp)
}
func (a *onlineCTABackendAdapter) ExitLong(h uint64, c string, q float64, t string, lp, sp float64) error {
	return a.rt.CTAExitLong(h, c, q, t, lp, sp)
}
func (a *onlineCTABackendAdapter) EnterShort(h uint64, c string, q float64, t string, lp, sp float64) error {
	return a.rt.CTAEnterShort(h, c, q, t, lp, sp)
}
func (a *onlineCTABackendAdapter) ExitShort(h uint64, c string, q float64, t string, lp, sp float64) error {
	return a.rt.CTAExitShort(h, c, q, t, lp, sp)
}
func (a *onlineCTABackendAdapter) SubBarEvents(h uint64, c, p string) error {
	return a.rt.CTASubBarEvents(h, c, p)
}
func (a *onlineCTABackendAdapter) SubTicks(h uint64, c string) error { return a.rt.CTASubTicks(h, c) }
func (a *onlineCTABackendAdapter) LogText(h uint64, l cta.LogLevel, m string) {
	a.rt.CTALogText(h, l, m)
}
func (a *onlineCTABackendAdapter) LoadUserData(h uint64, k, d string) string {
	return a.rt.CTALoadUserData(h, k, d)
}
func (a *onlineCTABackendAdapter) SaveUserData(h uint64, k, v string) { a.rt.CTASaveUserData(h, k, v) }
func (a *onlineCTABackendAdapter) SetChartKline(h uint64, c, p string) { a.rt.CTASetChartKline(h, c, p) }
func (a *onlineCTABackendAdapter) AddChartMark(h uint64, pr float64, ic, t string) {
	a.rt.CTAAddChartMark(h, pr, ic, t)
}
func (a *onlineCTABackendAdapter) RegisterIndex(h uint64, n string, t uint32) {
	a.rt.CTARegisterIndex(h, n, t)
}
func (a *onlineCTABackendAdapter) RegisterIndexLine(h uint64, n, ln string, t uint32) bool {
	return a.rt.CTARegisterIndexLine(h, n, ln, t)
}
func (a *onlineCTABackendAdapter) AddIndexBaseline(h uint64, n, ln string, v float64) bool {
	return a.rt.CTAAddIndexBaseline(h, n, ln, v)
}
func (a *onlineCTABackendAdapter) SetIndexValue(h uint64, n, ln string, v float64) bool {
	return a.rt.CTASetIndexValue(h, n, ln, v)
}

type cbGate struct {
	mu       sync.Mutex
	stopping atomic.Bool
	wg       sync.WaitGroup
}

func (g *cbGate) enter() bool {
	if g.stopping.Load() {
		return false
	}
	g.mu.Lock()
	if g.stopping.Load() {
		g.mu.Unlock()
		return false
	}
	g.wg.Add(1)
	g.mu.Unlock()
	return true
}

func (g *cbGate) leave() {
	g.wg.Done()
}

func (g *cbGate) isStopping() bool {
	return g.stopping.Load()
}

func (g *cbGate) stopAndDrain() {
	g.mu.Lock()
	g.stopping.Store(true)
	g.mu.Unlock()
	g.wg.Wait()
}

func validateOnlineMode(cfg OnlineCTAConfig) (cta.RunMode, error) {
	if err := ValidateTraderModule(cfg.RawTraderModule); err != nil {
		return 0, fmt.Errorf("%w in Go online host (only readonly or local sim allowed)", err)
	}
	switch strings.ToLower(strings.TrimSpace(cfg.Mode)) {
	case "", "readonly":
		return cta.ModeOnlineReadOnly, nil
	case "sim":
		return cta.ModeOnlineSim, nil
	default:
		return 0, fmt.Errorf("unsupported online mode %q (expected readonly or sim)", cfg.Mode)
	}
}

const defaultActionPolicyYAML = `default:
  order:
    - action: open
      limit: 0
`

func detectSessionName(sessionFile, explicit string) string {
	if explicit != "" {
		return explicit
	}
	raw, err := os.ReadFile(sessionFile)
	if err != nil {
		return "TRADING"
	}
	var m map[string]json.RawMessage
	if json.Unmarshal(raw, &m) != nil || len(m) == 0 {
		return "TRADING"
	}
	if _, ok := m["TRADING"]; ok {
		return "TRADING"
	}
	for k := range m {
		return k
	}
	return "TRADING"
}

// WriteWTOnlineConfig emits a WtPorter config.json configured for local DSB + optional ExtParser/ExtExecuter.
func WriteWTOnlineConfig(cfg OnlineCTAConfig, path string, mode cta.RunMode) error {
	basefiles := map[string]string{
		"commodity": cfg.CommodityFile,
		"contract":  cfg.ContractFile,
		"session":   cfg.SessionFile,
		"holiday":   cfg.HolidayFile,
	}
	data := map[string]interface{}{
		"store": map[string]interface{}{
			"module": "WtDataStorage",
			"path":   cfg.StorageDir,
		},
	}
	sessName := detectSessionName(cfg.SessionFile, cfg.SessionName)
	env := map[string]interface{}{
		"name":    "cta",
		"mode":    "product",
		"product": map[string]interface{}{"session": sessName},
		"filters": "",
		"fees":    cfg.FeesFile,
		"riskmon": map[string]interface{}{"active": false},
	}
	actPolicy := cfg.ActionPolicyFile
	if actPolicy == "" {
		actPolicy = filepath.Join(filepath.Dir(path), "actpolicy.yaml")
		if err := os.WriteFile(actPolicy, []byte(defaultActionPolicyYAML), 0o644); err != nil {
			return err
		}
	}
	doc := map[string]interface{}{
		"basefiles": basefiles,
		"data":      data,
		"env":       env,
		"parsers":   []interface{}{},
		"executers": []interface{}{},
		"bspolicy":  actPolicy,
	}
	_ = mode
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, raw, 0o644)
}

var jsonlMu sync.Mutex

func appendJSONL(path string, v interface{}) {
	b, err := json.Marshal(v)
	if err != nil {
		return
	}
	jsonlMu.Lock()
	defer jsonlMu.Unlock()
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return
	}
	defer f.Close()
	_, _ = f.Write(append(b, '\n'))
}

func writeStatus(path string, st OnlineStatus) {
	st.UpdatedAt = time.Now().Format(time.RFC3339Nano)
	data, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return
	}
	tmp := path + ".tmp"
	if os.WriteFile(tmp, data, 0o644) == nil {
		_ = os.Rename(tmp, path)
	}
}

// RunOnlineCTA launches a WtPorter CTA host in readonly or local sim mode with heartbeat & stop-request handling.
func RunOnlineCTA(rt porter.OnlineBackend, cfg OnlineCTAConfig, strategy cta.Strategy) (OnlineResult, error) {
	if rt == nil {
		return OnlineResult{}, errors.New("nil OnlineBackend")
	}
	if strategy == nil {
		return OnlineResult{}, errors.New("nil strategy")
	}
	mode, err := validateOnlineMode(cfg)
	if err != nil {
		return OnlineResult{}, err
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return OnlineResult{}, errors.New("empty OutDir")
	}
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return OnlineResult{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile,
		&cfg.ActionPolicyFile, &cfg.StopRequestFile, &cfg.StatusFile,
	); err != nil {
		return OnlineResult{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return OnlineResult{}, err
		}
	}

	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return OnlineResult{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return OnlineResult{}, err
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return OnlineResult{}, err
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
	execPath := filepath.Join(absOut, "exec_commands.jsonl")
	wtCfgPath := filepath.Join(absOut, "config.json")
	if err := WriteWTOnlineConfig(cfg, wtCfgPath, mode); err != nil {
		return OnlineResult{}, err
	}
	logCfgPath := cfg.LogConfigPath
	logCfgArg := logCfgPath
	if logCfgPath == "" {
		logCfgArg = "logcfg.yaml"
		logCfgPath = filepath.Join(absOut, logCfgArg)
		if err := os.WriteFile(logCfgPath, []byte(defaultLogCfgYAML), 0o644); err != nil {
			return OnlineResult{}, err
		}
	} else if rel, rerr := filepath.Rel(absOut, logCfgPath); rerr == nil {
		logCfgArg = rel
	}

	if err := rt.Load(cfg.LibraryPath); err != nil {
		return OnlineResult{}, err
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
		stats    cta.HostStats
		contexts = make(map[uint64]*contextImpl)
		execCmds int
		lastCmd  string
		subs     []string
	)

	recordErr := func(e error) {
		if e == nil || (gate.isStopping() && errors.Is(e, ErrHostAborted)) {
			return
		}
		mu.Lock()
		if firstErr == nil {
			firstErr = e
		}
		mu.Unlock()
	}
	hasFailed := func() bool {
		if gate.isStopping() {
			return true
		}
		mu.Lock()
		defer mu.Unlock()
		return firstErr != nil
	}
	adapter := &onlineCTABackendAdapter{rt: rt}
	getCtx := func(h uint64) *contextImpl {
		mu.Lock()
		defer mu.Unlock()
		c, ok := contexts[h]
		if !ok {
			c = newContextImpl(h, mode, adapter, &mu, &stats, cfg.CommodityRules, recordErr, hasFailed)
			c.onAudit = func(m cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
				appendJSONL(auditPath, map[string]interface{}{
					"time":    time.Now().Format(time.RFC3339Nano),
					"mode":    m.String(),
					"date":    d,
					"hm":      t,
					"op":      op,
					"code":    code,
					"qty":     qty,
					"tag":     tag,
					"limit":   lp,
					"stop":    sp,
					"blocked": blocked,
				})
			}
			contexts[h] = c
		}
		return c
	}

	cb := porter.Callbacks{
		OnEvent: func(evtID, curDate, curTime uint32) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if evtID == porter.EventBacktestEnd {
				mu.Lock()
				stats.BacktestEndReceived = true
				mu.Unlock()
			}
		},
		OnPanic: recordErr,
		OnInit: func(h uint64) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if hasFailed() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.InitCalls++
			mu.Unlock()
			if e := strategy.OnInit(getCtx(h)); e != nil {
				recordErr(e)
			}
		},
		OnSessionEvent: func(h uint64, curTDate uint32, isBegin bool) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			ctx := getCtx(h)
			if isBegin {
				if hasFailed() {
					mu.Lock()
					stats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				mu.Lock()
				stats.SessionBeginCalls++
				mu.Unlock()
				if e := strategy.OnSessionBegin(ctx, curTDate); e != nil {
					recordErr(e)
				}
			} else {
				if hasFailed() {
					mu.Lock()
					stats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				mu.Lock()
				stats.SessionEndCalls++
				mu.Unlock()
				if e := strategy.OnSessionEnd(ctx, curTDate); e != nil {
					recordErr(e)
				}
			}
		},
		OnTick: func(h uint64, stdCode string, tick cta.Tick) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			getCtx(h).handleTickEvent(strategy, stdCode, tick)
		},
		OnBar: func(h uint64, stdCode, period string, bar cta.Bar) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			getCtx(h).handleBarEvent(strategy, stdCode, period, bar)
		},
		OnCalculate: func(h uint64, curDate, curTime uint32) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			getCtx(h).handleCalculate(strategy, curDate, curTime)
		},
		OnCondTriggered: func(h uint64, stdCode string, target, price float64, userTag string) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			getCtx(h).handleCondTriggered(strategy, stdCode, target, price, userTag)
		},
		OnParserEvent: func(evtID uint32, id string) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
		},
		OnParserSub: func(id, fullCode string, isForSub bool) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if isForSub {
				mu.Lock()
				subs = append(subs, fullCode)
				mu.Unlock()
			}
		},
		OnExecInit: func(id string) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
		},
		OnExecCmd: func(id, stdCode string, targetPos float64) {
			if !gate.enter() {
				return
			}
			defer gate.leave()
			if hasFailed() {
				return
			}
			mu.Lock()
			execCmds++
			lastCmd = fmt.Sprintf("%s:%s=%v", id, stdCode, targetPos)
			mu.Unlock()
			appendJSONL(execPath, map[string]interface{}{
				"time":       time.Now().Format(time.RFC3339Nano),
				"executer":   id,
				"code":       stdCode,
				"target_pos": targetPos,
			})
		},
	}

	if err := rt.RegisterCTACallbacks(cb); err != nil {
		return OnlineResult{}, err
	}
	if cfg.UseExtParser {
		if err := rt.RegisterParserCallbacks(cb); err != nil {
			return OnlineResult{}, err
		}
	}
	if cfg.UseExtExecuter && mode == cta.ModeOnlineSim {
		if err := rt.RegisterExecCallbacks(cb); err != nil {
			return OnlineResult{}, err
		}
	}

	if err := rt.InitPorter(logCfgArg, true, absOut); err != nil {
		return OnlineResult{}, err
	}
	porterInited = true
	if err := rt.ConfigPorter(wtCfgPath, true); err != nil {
		return OnlineResult{}, err
	}
	if cfg.UseExtParser {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_go"
		}
		if !rt.CreateExtParser(pid) {
			return OnlineResult{}, fmt.Errorf("create_ext_parser(%s) returned false", pid)
		}
	}
	if cfg.UseExtExecuter && mode == cta.ModeOnlineSim {
		eid := cfg.ExecuterID
		if eid == "" {
			eid = "ext_exec_go"
		}
		if !rt.CreateExtExecuter(eid) {
			return OnlineResult{}, fmt.Errorf("create_ext_executer(%s) returned false", eid)
		}
	}

	handle, err := rt.CreateCTAContext(strategy.Name(), cfg.Slippage)
	if err != nil {
		return OnlineResult{}, err
	}
	getCtx(handle)

	st := OnlineStatus{
		State:         "running",
		Mode:          mode.String(),
		StrategyName:  strategy.Name(),
		PorterVersion: rt.Version(),
		PID:           os.Getpid(),
	}
	writeStatus(statusPath, st)

	if err := rt.RunPorter(true); err != nil {
		gate.stopAndDrain()
		st.State = "error"
		st.Error = err.Error()
		writeStatus(statusPath, st)
		return OnlineResult{Status: st, AuditLogPath: auditPath, ExecLogPath: execPath, StatusPath: statusPath, OutDir: absOut}, err
	}

	// Push any scripted replay ticks via ExtParser.
	if cfg.UseExtParser && len(cfg.ReplayTicks) > 0 {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_go"
		}
		for _, t := range cfg.ReplayTicks {
			_ = rt.ParserPushQuote(pid, t, 1)
		}
	}

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)
	defer signal.Stop(sigCh)

	maxWait := cfg.MaxRunSeconds
	if maxWait <= 0 {
		maxWait = 2
	}
	deadline := time.Now().Add(time.Duration(maxWait) * time.Second)
	ticker := time.NewTicker(100 * time.Millisecond)
	defer ticker.Stop()

	stopRequested := false
	for !stopRequested {
		select {
		case <-sigCh:
			stopRequested = true
		case <-ticker.C:
			if _, serr := os.Stat(stopPath); serr == nil {
				stopRequested = true
			} else if time.Now().After(deadline) {
				stopRequested = true
			}
			mu.Lock()
			st.Stats = stats
			st.ExecCommands = execCmds
			st.LastExecCmd = lastCmd
			st.ParserSubs = append([]string(nil), subs...)
			st.StopRequested = stopRequested
			mu.Unlock()
			writeStatus(statusPath, st)
		}
	}

	gate.stopAndDrain()

	mu.Lock()
	st.State = "stopped"
	st.StopRequested = true
	st.Stats = stats
	st.ExecCommands = execCmds
	st.LastExecCmd = lastCmd
	st.ParserSubs = append([]string(nil), subs...)
	finalErr := firstErr
	if finalErr != nil {
		st.State = "error"
		st.Error = finalErr.Error()
	}
	mu.Unlock()
	writeStatus(statusPath, st)

	return OnlineResult{
		Status:       st,
		AuditLogPath: auditPath,
		ExecLogPath:  execPath,
		StatusPath:   statusPath,
		OutDir:       absOut,
	}, finalErr
}
