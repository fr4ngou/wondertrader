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
	"wondertrader/wtgo/pkg/hft"
)

// HFTOnlineConfig configures WtPorter online HFT runtime (readonly or local TraderMocker sim only).
type HFTOnlineConfig struct {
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
	TraderID        string     `json:"trader_id,omitempty"`
	Slippage        int32      `json:"slippage"`
	UseExtParser    bool       `json:"use_ext_parser"`
	ParserID        string     `json:"parser_id,omitempty"`
	StopRequestFile string     `json:"stop_request_file,omitempty"`
	StatusFile      string     `json:"status_file,omitempty"`
	MaxRunSeconds   int        `json:"max_run_seconds"`
	ReplayTicks     []cta.Tick `json:"replay_ticks,omitempty"`
	SkipManifestChk bool                         `json:"skip_manifest_check,omitempty"`
	RawTraderModule string                       `json:"trader_module,omitempty"`
	CommodityRules  map[string]cta.CommodityRule `json:"-"`
}

// HFTOnlineStatus is periodically persisted to status.json.
type HFTOnlineStatus struct {
	State         string    `json:"state"`
	Mode          string    `json:"mode"`
	StrategyName  string    `json:"strategy_name"`
	PorterVersion string    `json:"porter_version"`
	PID           int       `json:"pid"`
	UpdatedAt     string    `json:"updated_at"`
	StopRequested bool      `json:"stop_requested"`
	Stats         hft.Stats `json:"stats"`
	Error         string    `json:"error,omitempty"`
}

// RunOnlineHFT runs an online HFT strategy on WtPorter in readonly or local TraderMocker sim mode.
func RunOnlineHFT(rt porter.OnlineBackend, cfg HFTOnlineConfig, stra hft.Strategy) (HFTOnlineStatus, error) {
	if rt == nil || stra == nil {
		return HFTOnlineStatus{}, errors.New("nil backend or strategy")
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return HFTOnlineStatus{}, errors.New("empty OutDir")
	}
	mode, err := validateOnlineMode(OnlineCTAConfig{Mode: cfg.Mode, RawTraderModule: cfg.RawTraderModule})
	if err != nil {
		return HFTOnlineStatus{}, err
	}
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return HFTOnlineStatus{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile,
		&cfg.StopRequestFile, &cfg.StatusFile,
	); err != nil {
		return HFTOnlineStatus{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return HFTOnlineStatus{}, err
		}
	}
	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return HFTOnlineStatus{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return HFTOnlineStatus{}, err
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return HFTOnlineStatus{}, err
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

	traderID := cfg.TraderID
	if traderID == "" {
		traderID = "sim_mocker"
	}
	traders := []interface{}{}
	if mode == cta.ModeOnlineSim {
		traders = append(traders, map[string]interface{}{
			"active":  true,
			"id":      traderID,
			"module":  "TraderMocker",
			"latency": 0,
			"riskmon": map[string]interface{}{"active": false},
		})
	}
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
			"name":    "hft",
			"mode":    "product",
			"product": map[string]interface{}{"session": sessName},
			"fees":    cfg.FeesFile,
			"riskmon": map[string]interface{}{"active": false},
		},
		"parsers":  []interface{}{},
		"traders":  traders,
		"bspolicy": actPolicy,
	}
	wtCfg := filepath.Join(absOut, "config.json")
	if b, merr := json.MarshalIndent(doc, "", "  "); merr != nil {
		return HFTOnlineStatus{}, merr
	} else if werr := os.WriteFile(wtCfg, b, 0o644); werr != nil {
		return HFTOnlineStatus{}, werr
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
		return HFTOnlineStatus{}, err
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
		stats    hft.Stats
		ctxs     = make(map[uint64]*hftCtxImpl)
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
	getCtx := func(h uint64) *hftCtxImpl {
		mu.Lock()
		defer mu.Unlock()
		if c, ok := ctxs[h]; ok {
			return c
		}
		c := &hftCtxImpl{
			handle:    h,
			mode:      mode,
			subTicks:  func(s string) error { return rt.HFTSubTicks(h, s) },
			subOrdQue: func(s string) error { return rt.HFTSubOrdQue(h, s) },
			subOrdDtl: func(s string) error { return rt.HFTSubOrdDtl(h, s) },
			subTrans:  func(s string) error { return rt.HFTSubTrans(h, s) },
			getBars:   func(s, p string, n uint32) ([]cta.Bar, error) { return rt.HFTGetBars(h, s, p, n) },
			getTicks:  func(s string, n uint32) ([]cta.Tick, error) { return rt.HFTGetTicks(h, s, n) },
			getOrdQue: func(s string, n uint32) ([]cta.OrdQue, error) { return rt.HFTGetOrdQue(h, s, n) },
			getOrdDtl: func(s string, n uint32) ([]cta.OrdDtl, error) { return rt.HFTGetOrdDtl(h, s, n) },
			getTrans:  func(s string, n uint32) ([]cta.Trans, error) { return rt.HFTGetTrans(h, s, n) },
			getPos:    func(s string, v bool) float64 { return rt.HFTGetPosition(h, s, v) },
			getProfit: func(s string) float64 { return rt.HFTGetPositionProfit(h, s) },
			getAvgPx:  func(s string) float64 { return rt.HFTGetPositionAvgPx(h, s) },
			getUndone: func(s string) float64 { return rt.HFTGetUndone(h, s) },
			getPrice:  rt.HFTGetPrice,
			getDate:   rt.HFTGetDate,
			getTime:   rt.HFTGetTime,
			getSecs:   rt.HFTGetSecs,
			buy:       func(s string, pr, q float64, t string, f int) ([]uint32, error) { return rt.HFTBuy(h, s, pr, q, t, f) },
			sell:      func(s string, pr, q float64, t string, f int) ([]uint32, error) { return rt.HFTSell(h, s, pr, q, t, f) },
			cancel:    func(id uint32) bool { return rt.HFTCancel(h, id) },
			cancelAll: func(s string, b bool) ([]uint32, error) { return rt.HFTCancelAll(h, s, b) },
			logText:   func(l cta.LogLevel, m string) { rt.HFTLogText(h, l, m) },
			loadUD:    func(k, d string) string { return rt.HFTLoadUserData(h, k, d) },
			saveUD:    func(k, v string) { rt.HFTSaveUserData(h, k, v) },
			statsMu:   &mu,
			stats:     &stats,
			rules:     cfg.CommodityRules,
			aborted:   aborted,
			onAudit: func(m cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
				appendJSONL(auditPath, map[string]interface{}{
					"time": time.Now().Format(time.RFC3339Nano), "mode": m.String(),
					"date": d, "hm": t, "op": op, "code": code, "qty": qty, "tag": tag, "price": lp, "blocked": blocked,
				})
			},
		}
		ctxs[h] = c
		return c
	}

	cb := porter.Callbacks{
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
		OnHftChannel: func(h uint64, tr string, evt uint32) {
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
			if evt == porter.ChnlEventReady {
				mu.Lock()
				stats.ChannelReadyEvents++
				mu.Unlock()
				recErr(stra.OnChannelReady(getCtx(h), tr))
			} else {
				mu.Lock()
				stats.ChannelLostEvents++
				mu.Unlock()
				recErr(stra.OnChannelLost(getCtx(h), tr))
			}
		},
		OnHftEntrust: func(h uint64, lid uint32, code string, ok bool, msg, tag string) {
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
			stats.EntrustEvents++
			mu.Unlock()
			recErr(stra.OnEntrust(getCtx(h), lid, code, ok, msg, tag))
		},
		OnHftOrder: func(h uint64, lid uint32, code string, isBuy bool, tq, lq, px float64, cnl bool, tag string) {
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
			stats.OrderEvents++
			mu.Unlock()
			recErr(stra.OnOrder(getCtx(h), lid, code, isBuy, tq, lq, px, cnl, tag))
		},
		OnHftTrade: func(h uint64, lid uint32, code string, isBuy bool, vol, px float64, tag string) {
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
			stats.TradeEvents++
			mu.Unlock()
			recErr(stra.OnTrade(getCtx(h), lid, code, isBuy, vol, px, tag))
		},
		OnHftPos: func(h uint64, code string, isLong bool, pv, pa, nv, na float64) {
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
			stats.PositionEvents++
			mu.Unlock()
			if ps, ok := stra.(hft.PositionAwareStrategy); ok {
				recErr(ps.OnPosition(getCtx(h), code, isLong, pv, pa, nv, na))
			}
		},
		OnOrdQue: func(h uint64, code string, q cta.OrdQue) {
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
			stats.OrdQueEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnOrdQue(getCtx(h), code, q))
			}
		},
		OnOrdDtl: func(h uint64, code string, d cta.OrdDtl) {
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
			stats.OrdDtlEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnOrdDtl(getCtx(h), code, d))
			}
		},
		OnTrans: func(h uint64, code string, x cta.Trans) {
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
			stats.TransEvents++
			mu.Unlock()
			if l2, ok := stra.(hft.L2Strategy); ok {
				recErr(l2.OnTrans(getCtx(h), code, x))
			}
		},
		OnParserEvent: func(uint32, string) {},
		OnParserSub:   func(string, string, bool) {},
	}
	if err := rt.RegisterHFTCallbacks(cb); err != nil {
		return HFTOnlineStatus{}, err
	}
	if cfg.UseExtParser {
		if err := rt.RegisterParserCallbacks(cb); err != nil {
			return HFTOnlineStatus{}, err
		}
	}
	if err := rt.InitPorter(logArg, true, absOut); err != nil {
		return HFTOnlineStatus{}, err
	}
	porterInited = true
	if err := rt.ConfigPorter(wtCfg, true); err != nil {
		return HFTOnlineStatus{}, err
	}
	if cfg.UseExtParser {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_hft"
		}
		if !rt.CreateExtParser(pid) {
			return HFTOnlineStatus{}, fmt.Errorf("create_ext_parser(%s) failed", pid)
		}
	}
	h, err := rt.CreateHFTContext(stra.Name(), traderID, true, cfg.Slippage)
	if err != nil {
		return HFTOnlineStatus{}, err
	}
	getCtx(h)
	if err := rt.RunPorter(true); err != nil {
		return HFTOnlineStatus{}, err
	}
	if cfg.UseExtParser && len(cfg.ReplayTicks) > 0 {
		pid := cfg.ParserID
		if pid == "" {
			pid = "ext_parser_hft"
		}
		for _, tk := range cfg.ReplayTicks {
			_ = rt.ParserPushQuote(pid, tk, 1)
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
	st := HFTOnlineStatus{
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
	_ = strings.TrimSpace
	return st, finalErr
}
