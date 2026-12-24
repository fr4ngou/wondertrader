package host

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"

	"wondertrader/wtgo/internal/abi"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
)

func absIfNonEmpty(p string) (string, error) {
	if strings.TrimSpace(p) == "" {
		return p, nil
	}
	return filepath.Abs(p)
}

func absLibraryIfRelativePath(p string) (string, error) {
	if strings.TrimSpace(p) == "" || !strings.ContainsAny(p, `/\`) {
		return p, nil
	}
	return filepath.Abs(p)
}

func resolvePaths(ptrs ...*string) error {
	for _, p := range ptrs {
		abs, err := absIfNonEmpty(*p)
		if err != nil {
			return err
		}
		*p = abs
	}
	return nil
}

// BacktestConfig defines everything needed to run one single-strategy CTA local DSB backtest.
type BacktestConfig struct {
	LibraryPath        string                       `json:"library_path"`
	RuntimeDir         string                       `json:"runtime_dir"`
	OutDir             string                       `json:"out_dir"`
	LogConfigPath      string                       `json:"log_config_path"`
	StorageDir         string                       `json:"storage_dir"`
	CommodityFile      string                       `json:"commodity_file"`
	ContractFile       string                       `json:"contract_file"`
	SessionFile        string                       `json:"session_file"`
	HolidayFile        string                       `json:"holiday_file"`
	FeesFile           string                       `json:"fees_file"`
	AdjFactorFile      string                       `json:"adj_factor_file,omitempty"`
	StartTime          uint64                       `json:"stime"`
	EndTime            uint64                       `json:"etime"`
	Slippage           int32                        `json:"slippage"`
	RatioSlippage      bool                         `json:"ratio_slippage"`
	PersistData        bool                         `json:"persist_data"`
	EnableTick         bool                         `json:"enable_tick"`
	SkipManifestChk    bool                         `json:"skip_manifest_check,omitempty"`
	AllowEmptySchedule bool                         `json:"allow_empty_schedule,omitempty"`
	ExtDataAutoTrans   bool                         `json:"ext_data_auto_trans,omitempty"`
	CommodityRules     map[string]cta.CommodityRule `json:"-"`
	ExtDataLoader      cta.ExtDataLoader            `json:"-"`
}

// BacktestResult reports execution outcome and host invariants for a single run.
type BacktestResult struct {
	PorterVersion string        `json:"porter_version"`
	StrategyName  string        `json:"strategy_name"`
	Handle        uint64        `json:"handle"`
	Stats         cta.HostStats `json:"stats"`
	OutDir        string        `json:"out_dir"`
	StrategyOut   string        `json:"strategy_out"`
}

// WriteWTBacktestConfig emits a WT configbt.json WITHOUT a "cta" top-level key
// so WtBtRunner::config does not instantiate a factory mocker that conflicts
// with init_cta_mocker.
func WriteWTBacktestConfig(cfg BacktestConfig, path string) error {
	basefiles := map[string]string{
		"commodity": cfg.CommodityFile,
		"contract":  cfg.ContractFile,
		"session":   cfg.SessionFile,
		"holiday":   cfg.HolidayFile,
	}
	replayer := map[string]interface{}{
		"basefiles": basefiles,
		"fees":      cfg.FeesFile,
		"mode":      "wtp",
		"path":      cfg.StorageDir,
		"store": map[string]string{
			"path": cfg.StorageDir,
		},
		"tick":  cfg.EnableTick,
		"stime": cfg.StartTime,
		"etime": cfg.EndTime,
	}
	if cfg.AdjFactorFile != "" {
		replayer["adjfactor"] = cfg.AdjFactorFile
	}
	doc := map[string]interface{}{
		"env": map[string]string{
			"mocker": "cta",
		},
		"replayer": replayer,
	}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, data, 0o644)
}

const defaultLogCfgYAML = `root:
  level: warn
  async: false
  sinks:
    - type: console
      pattern: "[%Y-%m-%d %H:%M:%S.%e] [%l] %v"
`

// VerifyRuntimeManifest ensures manifest.json exists and matches ExpectedABIRevision (12).
func VerifyRuntimeManifest(runtimeDir string) error {
	manifestPath := filepath.Join(runtimeDir, "manifest.json")
	raw, err := os.ReadFile(manifestPath)
	if err != nil {
		return fmt.Errorf("read runtime manifest %s: %w", manifestPath, err)
	}
	var m struct {
		ABIRevision int    `json:"wtpy_abi_revision"`
		System      string `json:"system"`
		Arch        string `json:"architecture"`
	}
	if err := json.Unmarshal(raw, &m); err != nil {
		return fmt.Errorf("parse runtime manifest %s: %w", manifestPath, err)
	}
	if m.ABIRevision != abi.ExpectedABIRevision {
		return fmt.Errorf("runtime ABI revision mismatch: got %d, want %d (%s)", m.ABIRevision, abi.ExpectedABIRevision, manifestPath)
	}
	return nil
}

// RunBacktest executes a single-strategy synchronous CTA backtest in the current process.
func RunBacktest(backend porter.BacktestBackend, cfg BacktestConfig, strategy cta.Strategy) (BacktestResult, error) {
	if backend == nil {
		return BacktestResult{}, errors.New("nil backend")
	}
	if strategy == nil {
		return BacktestResult{}, errors.New("nil strategy")
	}
	if strings.TrimSpace(cfg.OutDir) == "" {
		return BacktestResult{}, errors.New("empty OutDir")
	}
	var err error
	if cfg.LibraryPath, err = absLibraryIfRelativePath(cfg.LibraryPath); err != nil {
		return BacktestResult{}, err
	}
	if err := resolvePaths(
		&cfg.RuntimeDir, &cfg.LogConfigPath,
		&cfg.StorageDir, &cfg.CommodityFile, &cfg.ContractFile,
		&cfg.SessionFile, &cfg.HolidayFile, &cfg.FeesFile, &cfg.AdjFactorFile,
	); err != nil {
		return BacktestResult{}, err
	}
	if !cfg.SkipManifestChk && cfg.RuntimeDir != "" {
		if err := VerifyRuntimeManifest(cfg.RuntimeDir); err != nil {
			return BacktestResult{}, err
		}
	}

	absOut, err := filepath.Abs(cfg.OutDir)
	if err != nil {
		return BacktestResult{}, err
	}
	if err := os.MkdirAll(absOut, 0o755); err != nil {
		return BacktestResult{}, err
	}

	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absOut); err != nil {
		return BacktestResult{}, fmt.Errorf("chdir to output dir %s: %w", absOut, err)
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}

	wtCfgPath := filepath.Join(absOut, "configbt.json")
	if err := WriteWTBacktestConfig(cfg, wtCfgPath); err != nil {
		return BacktestResult{}, err
	}

	logCfgPath := cfg.LogConfigPath
	if logCfgPath == "" {
		logCfgPath = filepath.Join(absOut, "logcfgbt.yaml")
		if err := os.WriteFile(logCfgPath, []byte(defaultLogCfgYAML), 0o644); err != nil {
			return BacktestResult{}, err
		}
	}

	if err := backend.Load(cfg.LibraryPath); err != nil {
		return BacktestResult{}, err
	}
	defer backend.Close()

	var (
		mu       sync.Mutex
		firstErr error
		contexts = make(map[uint64]*contextImpl)
		stats    cta.HostStats
	)

	recordErr := func(err error) {
		if err == nil {
			return
		}
		mu.Lock()
		if firstErr == nil {
			firstErr = err
		}
		mu.Unlock()
	}

	hasFailed := func() bool {
		mu.Lock()
		failed := firstErr != nil
		mu.Unlock()
		return failed
	}

	getCtx := func(h uint64) *contextImpl {
		mu.Lock()
		defer mu.Unlock()
		c, ok := contexts[h]
		if !ok {
			c = newContextImpl(h, cta.ModeBacktest, backend, &mu, &stats, cfg.CommodityRules, recordErr, hasFailed)
			contexts[h] = c
		}
		return c
	}

	cb := porter.Callbacks{
		OnEvent: func(evtID, curDate, curTime uint32) {
			if evtID == porter.EventBacktestEnd {
				mu.Lock()
				stats.BacktestEndReceived = true
				mu.Unlock()
			}
		},
		OnPanic: recordErr,
		OnInit: func(handle uint64) {
			if hasFailed() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.InitCalls++
			mu.Unlock()
			if err := strategy.OnInit(getCtx(handle)); err != nil {
				recordErr(err)
			}
		},
		OnSessionEvent: func(handle uint64, curTDate uint32, isBegin bool) {
			ctx := getCtx(handle)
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
				if err := strategy.OnSessionBegin(ctx, curTDate); err != nil {
					recordErr(err)
				}
			} else {
				mu.Lock()
				stats.SessionEndCalls++
				mu.Unlock()
				if hasFailed() {
					mu.Lock()
					stats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				if err := strategy.OnSessionEnd(ctx, curTDate); err != nil {
					recordErr(err)
				}
			}
		},
		OnTick: func(handle uint64, stdCode string, tick cta.Tick) {
			getCtx(handle).handleTickEvent(strategy, stdCode, tick)
		},
		OnBar: func(handle uint64, stdCode, period string, bar cta.Bar) {
			getCtx(handle).handleBarEvent(strategy, stdCode, period, bar)
		},
		OnCalculate: func(handle uint64, curDate, curTime uint32) {
			getCtx(handle).handleCalculate(strategy, curDate, curTime)
		},
		OnCondTriggered: func(handle uint64, stdCode string, target, price float64, userTag string) {
			getCtx(handle).handleCondTriggered(strategy, stdCode, target, price, userTag)
		},
	}

	if cfg.ExtDataLoader != nil {
		loader := cfg.ExtDataLoader
		cb.OnLoadFinalBars = loader.LoadFinalHisBars
		cb.OnLoadRawBars = loader.LoadRawHisBars
		cb.OnLoadAdjFactors = loader.LoadAdjFactors
		cb.OnLoadRawTicks = loader.LoadRawTicks
	}

	if err := backend.RegisterCallbacks(cb); err != nil {
		return BacktestResult{}, err
	}
	if cfg.ExtDataLoader != nil {
		if ext, ok := backend.(porter.ExtDataBackend); ok {
			if err := ext.RegisterExtDataLoader(cfg.ExtDataAutoTrans); err != nil {
				return BacktestResult{}, err
			}
		}
	}
	if err := backend.InitBacktest(logCfgPath, true, absOut); err != nil {
		return BacktestResult{}, err
	}
	btReleased := false
	defer func() {
		if !btReleased {
			btReleased = true
			_ = backend.ReleaseBacktest()
		}
	}()
	if err := backend.ConfigBacktest(wtCfgPath, true); err != nil {
		return BacktestResult{}, err
	}
	if err := backend.SetTimeRange(cfg.StartTime, cfg.EndTime); err != nil {
		return BacktestResult{}, err
	}
	if err := backend.EnableTick(cfg.EnableTick); err != nil {
		return BacktestResult{}, err
	}

	handle, err := backend.InitCTAMocker(strategy.Name(), cfg.Slippage, false, cfg.PersistData, false, cfg.RatioSlippage)
	if err != nil {
		return BacktestResult{}, err
	}
	getCtx(handle)

	runErr := backend.RunBacktest(true, false)
	btReleased = true
	relErr := backend.ReleaseBacktest()

	mu.Lock()
	finalStats := stats
	finalFirstErr := firstErr
	mu.Unlock()

	res := BacktestResult{
		PorterVersion: backend.Version(),
		StrategyName:  strategy.Name(),
		Handle:        handle,
		Stats:         finalStats,
		OutDir:        absOut,
		StrategyOut:   filepath.Join(absOut, strategy.Name()),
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
		return res, errors.New("backtest returned without EVENT_BACKTEST_END")
	}
	if !cfg.AllowEmptySchedule && finalStats.CalcCalls == 0 {
		return res, fmt.Errorf("%w: init_calls=%d bars_accepted=%d missing_turns_skipped=%d backtest_end=%v",
			ErrNoEffectiveSchedule, finalStats.InitCalls, finalStats.BarEventsAccepted, finalStats.MissingTurnsSkipped, finalStats.BacktestEndReceived)
	}
	return res, nil
}
