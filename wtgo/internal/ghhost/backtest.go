package ghhost

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/registry"
)

// GHBacktestSpec configures one Guanheng-managed Go backtest run.
type GHBacktestSpec struct {
	RuntimeDir         string              `json:"runtime_dir"`
	LibraryPath        string              `json:"library_path"`
	WorkDir            string              `json:"work_dir,omitempty"`
	OutDir             string              `json:"out_dir"`
	WTConfigPath       string              `json:"wt_config_path"`
	LogConfigPath      string              `json:"log_config_path,omitempty"`
	CommodityFile      string              `json:"commodity_file"`
	StartTime          uint64              `json:"stime,omitempty"`
	EndTime            uint64              `json:"etime,omitempty"`
	EnableTick         bool                `json:"enable_tick,omitempty"`
	InitialCapital     float64             `json:"initial_capital,omitempty"`
	ReplayProgressPath string              `json:"replay_progress_path,omitempty"`
	JobID              string              `json:"job_id,omitempty"`
	Member             registry.MemberSpec `json:"member"`
}

type ghBacktestSummary struct {
	Engine        string         `json:"engine"`
	PorterVersion string         `json:"porter_version"`
	StrategyName  string         `json:"strategy_name"`
	Handle        uint64         `json:"handle"`
	CTAStats      *cta.HostStats `json:"cta_stats,omitempty"`
	HFTStats      *hft.Stats     `json:"hft_stats,omitempty"`
	OutDir        string         `json:"out_dir"`
	Error         string         `json:"error,omitempty"`
}

type replayProgressTracker struct {
	mu         sync.Mutex
	path       string
	jobID      string
	metric     string
	points     [][2]interface{}
	lastSample time.Time
	lastDump   time.Time
}

func newReplayProgressTracker(path, jobID, metric string) *replayProgressTracker {
	if strings.TrimSpace(path) == "" {
		return nil
	}
	if strings.TrimSpace(metric) == "" {
		metric = "net"
	}
	return &replayProgressTracker{
		path:   path,
		jobID:  jobID,
		metric: metric,
	}
}

func (r *replayProgressTracker) shouldSample() bool {
	if r == nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.points) == 0 || time.Since(r.lastSample) >= 500*time.Millisecond
}

func decimatePoints(pts [][2]interface{}, maxPoints int) [][2]interface{} {
	n := len(pts)
	if n <= maxPoints || maxPoints < 2 {
		return pts
	}
	out := make([][2]interface{}, maxPoints)
	out[0] = pts[0]
	out[maxPoints-1] = pts[n-1]
	for i := 1; i < maxPoints-1; i++ {
		idx := i * (n - 1) / (maxPoints - 1)
		out[i] = pts[idx]
	}
	return out
}

func (r *replayProgressTracker) add(stamp string, value float64) {
	if r == nil || stamp == "" || math.IsNaN(value) || math.IsInf(value, 0) {
		return
	}
	r.mu.Lock()
	r.lastSample = time.Now()
	if n := len(r.points); n > 0 {
		lastStamp, _ := r.points[n-1][0].(string)
		if stamp < lastStamp {
			r.mu.Unlock()
			return
		}
		if stamp == lastStamp {
			r.points[n-1][1] = value
		} else {
			r.points = append(r.points, [2]interface{}{stamp, value})
		}
	} else {
		r.points = append(r.points, [2]interface{}{stamp, value})
	}
	if len(r.points) > 300 {
		r.points = decimatePoints(r.points, 300)
	}
	shouldFlush := time.Since(r.lastDump) >= 500*time.Millisecond
	if shouldFlush {
		r.lastDump = time.Now()
		r.flushLocked()
	}
	r.mu.Unlock()
}

func (r *replayProgressTracker) flush() {
	if r == nil {
		return
	}
	r.mu.Lock()
	r.flushLocked()
	r.mu.Unlock()
}

func (r *replayProgressTracker) flushLocked() {
	if len(r.points) == 0 {
		return
	}
	doc := struct {
		Job    string           `json:"job"`
		Metric string           `json:"metric"`
		Points [][2]interface{} `json:"points"`
	}{
		Job:    r.jobID,
		Metric: r.metric,
		Points: r.points,
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		return
	}
	_ = os.MkdirAll(filepath.Dir(r.path), 0o755)
	tmp := r.path + ".tmp"
	if os.WriteFile(tmp, raw, 0o644) == nil {
		_ = os.Rename(tmp, r.path)
	}
}

func inferBacktestEngine(member registry.MemberSpec) (string, error) {
	eng := strings.ToLower(strings.TrimSpace(member.Engine))
	if eng == "" {
		if registry.Has("cta", member.Entrypoint) {
			return "cta", nil
		}
		if registry.Has("hft", member.Entrypoint) {
			return "hft", nil
		}
		return "cta", nil
	}
	if eng != "cta" && eng != "hft" {
		return "", fmt.Errorf("unsupported backtest engine %q (expected cta or hft)", member.Engine)
	}
	return eng, nil
}

func writeGHBacktestSummary(outDir string, sum ghBacktestSummary) {
	raw, err := json.MarshalIndent(sum, "", "  ")
	if err != nil {
		return
	}
	_ = os.WriteFile(filepath.Join(outDir, "gh_backtest_summary.json"), raw, 0o644)
}

// RunManagedBacktest runs one Guanheng-managed CTA or HFT backtest against native or fake backends.
func RunManagedBacktest(btBackend porter.BacktestBackend, hftBackend porter.HFTBacktestBackend, spec GHBacktestSpec) error {
	if strings.TrimSpace(spec.OutDir) == "" {
		return errors.New("empty out_dir")
	}
	if strings.TrimSpace(spec.WTConfigPath) == "" {
		return errors.New("empty wt_config_path")
	}
	engine, err := inferBacktestEngine(spec.Member)
	if err != nil {
		return err
	}
	if spec.RuntimeDir != "" {
		absRT, err := filepath.Abs(spec.RuntimeDir)
		if err != nil {
			return err
		}
		if err := host.VerifyRuntimeManifest(absRT); err != nil {
			return err
		}
	}
	absOutDir, err := filepath.Abs(spec.OutDir)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(absOutDir, 0o755); err != nil {
		return err
	}
	absWTCfg, err := filepath.Abs(spec.WTConfigPath)
	if err != nil {
		return err
	}
	libPath, err := host.AbsLibraryIfRelativePath(spec.LibraryPath)
	if err != nil {
		return err
	}

	var rules map[string]cta.CommodityRule
	if strings.TrimSpace(spec.CommodityFile) != "" {
		absComm, err := filepath.Abs(spec.CommodityFile)
		if err != nil {
			return err
		}
		rules, err = host.LoadCommodityRules(absComm)
		if err != nil {
			return err
		}
	}

	logCfgPath := spec.LogConfigPath
	if strings.TrimSpace(logCfgPath) != "" {
		logCfgPath, err = filepath.Abs(logCfgPath)
		if err != nil {
			return err
		}
	} else {
		logCfgPath = filepath.Join(absOutDir, "logcfgbt.yaml")
		if err := os.WriteFile(logCfgPath, []byte(host.DefaultLogConfigYAML()), 0o644); err != nil {
			return err
		}
	}

	var replayPath string
	if strings.TrimSpace(spec.ReplayProgressPath) != "" {
		replayPath, err = filepath.Abs(spec.ReplayProgressPath)
		if err != nil {
			return err
		}
	}
	metric := "net"
	if engine == "hft" {
		metric = "floating"
	} else if spec.InitialCapital > 0 {
		metric = "equity"
	}
	progress := newReplayProgressTracker(replayPath, spec.JobID, metric)

	workDir := absOutDir
	if strings.TrimSpace(spec.WorkDir) != "" {
		workDir, err = filepath.Abs(spec.WorkDir)
		if err != nil {
			return err
		}
		if err := os.MkdirAll(workDir, 0o755); err != nil {
			return err
		}
	}
	origWD, wdErr := os.Getwd()
	if err := os.Chdir(workDir); err != nil {
		return fmt.Errorf("chdir to work dir %s: %w", workDir, err)
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}

	if engine == "hft" {
		return runManagedHFTBacktest(hftBackend, spec, libPath, absOutDir, absWTCfg, logCfgPath, rules, progress)
	}
	return runManagedCTABacktest(btBackend, spec, libPath, absOutDir, absWTCfg, logCfgPath, rules, progress)
}

func formatCTAStamp(curDate, curTime uint32, isDaily bool) string {
	if curDate == 0 {
		return ""
	}
	if isDaily {
		return fmt.Sprintf("%08d", curDate)
	}
	return fmt.Sprintf("%08d%04d", curDate, curTime)
}

func isCTAPeriodDaily(params map[string]interface{}) bool {
	if params == nil {
		return true
	}
	p := strings.ToLower(strings.TrimSpace(registry.ParamString(params, "period", "")))
	if p == "" {
		return true
	}
	return p == "d1" || strings.HasPrefix(p, "d")
}

func runManagedCTABacktest(
	btBackend porter.BacktestBackend,
	spec GHBacktestSpec,
	libPath, absOutDir, absWTCfg, logCfgPath string,
	rules map[string]cta.CommodityRule,
	progress *replayProgressTracker,
) error {
	if btBackend == nil {
		return errors.New("nil BacktestBackend")
	}
	stra, err := registry.BuildCTA(spec.Member)
	if err != nil {
		return err
	}
	straName := spec.Member.InstanceName
	if strings.TrimSpace(straName) == "" {
		straName = stra.Name()
	}

	if err := btBackend.Load(libPath); err != nil {
		return err
	}
	defer btBackend.Close()

	var (
		mu           sync.Mutex
		firstErr     error
		contexts     = make(map[uint64]*host.GHCTAContext)
		stats        cta.HostStats
		activeHandle uint64
		lastStamp    string
		isDaily      = isCTAPeriodDaily(spec.Member.Parameters)
	)
	recordErr := func(e error) {
		if e == nil {
			return
		}
		mu.Lock()
		if firstErr == nil {
			firstErr = e
		}
		mu.Unlock()
	}
	hasFailed := func() bool {
		mu.Lock()
		defer mu.Unlock()
		return firstErr != nil
	}
	var getCtx func(h uint64) *host.GHCTAContext
	hooks := host.GHContextHooks{
		OnCalcTick: func(curDate, curTime uint32, _ float64) {
			if progress == nil {
				return
			}
			stamp := formatCTAStamp(curDate, curTime, isDaily)
			mu.Lock()
			h := activeHandle
			lastStamp = stamp
			mu.Unlock()
			if !progress.shouldSample() {
				return
			}
			val := getCtx(h).GetFundData(0)
			if spec.InitialCapital > 0 {
				val += spec.InitialCapital
			}
			progress.add(stamp, val)
		},
	}
	getCtx = func(h uint64) *host.GHCTAContext {
		mu.Lock()
		defer mu.Unlock()
		c, ok := contexts[h]
		if !ok {
			c = host.NewGHBacktestCTAContext(h, btBackend, &mu, &stats, rules, recordErr, hasFailed, hooks)
			contexts[h] = c
		}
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
		OnPanic: recordErr,
		OnInit: func(h uint64) {
			if hasFailed() {
				mu.Lock()
				stats.SuppressedAfterError++
				mu.Unlock()
				return
			}
			mu.Lock()
			stats.InitCalls++
			mu.Unlock()
			if err := stra.OnInit(getCtx(h).Context()); err != nil {
				recordErr(err)
			}
		},
		OnSessionEvent: func(h uint64, curTDate uint32, isBegin bool) {
			ctx := getCtx(h).Context()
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
				if err := stra.OnSessionBegin(ctx, curTDate); err != nil {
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
				if err := stra.OnSessionEnd(ctx, curTDate); err != nil {
					recordErr(err)
				}
			}
		},
		OnTick: func(h uint64, stdCode string, tick cta.Tick) {
			getCtx(h).HandleTickEvent(stra, stdCode, tick)
		},
		OnBar: func(h uint64, stdCode, period string, bar cta.Bar) {
			getCtx(h).HandleBarEvent(stra, stdCode, period, bar)
		},
		OnCalculate: func(h uint64, curDate, curTime uint32) {
			getCtx(h).HandleCalculate(stra, curDate, curTime)
		},
		OnCondTriggered: func(h uint64, stdCode string, target, price float64, userTag string) {
			getCtx(h).HandleCondTriggered(stra, stdCode, target, price, userTag)
		},
	}

	if err := btBackend.RegisterCallbacks(cb); err != nil {
		return err
	}
	if err := btBackend.InitBacktest(logCfgPath, true, absOutDir); err != nil {
		return err
	}
	btReleased := false
	defer func() {
		if !btReleased {
			btReleased = true
			_ = btBackend.ReleaseBacktest()
		}
	}()
	if err := btBackend.ConfigBacktest(absWTCfg, true); err != nil {
		return err
	}
	if spec.StartTime > 0 && spec.EndTime > 0 {
		if err := btBackend.SetTimeRange(spec.StartTime, spec.EndTime); err != nil {
			return err
		}
	}
	if err := btBackend.EnableTick(spec.EnableTick); err != nil {
		return err
	}
	handle, err := btBackend.InitCTAMocker(straName, spec.Member.Slippage, false, true, false, spec.Member.RatioSlip)
	if err != nil {
		return err
	}
	mu.Lock()
	activeHandle = handle
	mu.Unlock()
	getCtx(handle)

	runErr := btBackend.RunBacktest(true, false)
	if progress != nil {
		mu.Lock()
		stamp := lastStamp
		h := activeHandle
		mu.Unlock()
		if stamp != "" {
			val := getCtx(h).GetFundData(0)
			if spec.InitialCapital > 0 {
				val += spec.InitialCapital
			}
			progress.add(stamp, val)
		}
		progress.flush()
	}
	btReleased = true
	relErr := btBackend.ReleaseBacktest()

	mu.Lock()
	finalStats := stats
	finalFirstErr := firstErr
	mu.Unlock()

	var retErr error
	switch {
	case runErr != nil:
		retErr = runErr
	case finalFirstErr != nil:
		retErr = finalFirstErr
	case relErr != nil:
		retErr = relErr
	case !finalStats.BacktestEndReceived:
		retErr = errors.New("backtest returned without EVENT_BACKTEST_END")
	case finalStats.CalcCalls == 0:
		retErr = fmt.Errorf("%w: init_calls=%d bars_accepted=%d missing_turns_skipped=%d backtest_end=%v",
			host.ErrNoEffectiveSchedule, finalStats.InitCalls, finalStats.BarEventsAccepted, finalStats.MissingTurnsSkipped, finalStats.BacktestEndReceived)
	}

	sum := ghBacktestSummary{
		Engine:        "cta",
		PorterVersion: btBackend.Version(),
		StrategyName:  straName,
		Handle:        handle,
		CTAStats:      &finalStats,
		OutDir:        absOutDir,
	}
	if retErr != nil {
		sum.Error = retErr.Error()
	}
	writeGHBacktestSummary(absOutDir, sum)
	return retErr
}

func runManagedHFTBacktest(
	hftBackend porter.HFTBacktestBackend,
	spec GHBacktestSpec,
	libPath, absOutDir, absWTCfg, logCfgPath string,
	rules map[string]cta.CommodityRule,
	progress *replayProgressTracker,
) error {
	if hftBackend == nil {
		return errors.New("nil HFTBacktestBackend")
	}
	stra, err := registry.BuildHFT(spec.Member)
	if err != nil {
		return err
	}
	straName := spec.Member.InstanceName
	if strings.TrimSpace(straName) == "" {
		straName = stra.Name()
	}

	if err := hftBackend.Load(libPath); err != nil {
		return err
	}
	defer hftBackend.Close()

	var (
		mu             sync.Mutex
		firstErr       error
		stats          hft.Stats
		ctxs           = make(map[uint64]hft.Context)
		primaryCode    = registry.PrimaryCode(spec.Member)
		lastTickStamp  string
		lastTickCode   string
		lastTickHandle uint64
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
	getCtx := func(h uint64) hft.Context {
		mu.Lock()
		defer mu.Unlock()
		if c, ok := ctxs[h]; ok {
			return c
		}
		c := host.NewGHBacktestHFTContext(h, hftBackend, &mu, &stats, rules, aborted)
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
			if tick.ActionDate > 0 && !aborted() && progress != nil {
				stamp := fmt.Sprintf("%08d%04d", tick.ActionDate, tick.ActionTime/100000)
				pCode := primaryCode
				if pCode == "" {
					pCode = code
				}
				mu.Lock()
				lastTickStamp = stamp
				lastTickCode = pCode
				lastTickHandle = h
				mu.Unlock()
				if progress.shouldSample() {
					val := hftBackend.HFTGetPositionProfit(h, pCode)
					progress.add(stamp, val)
				}
			}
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

	if err := hftBackend.RegisterHFTCallbacks(cb); err != nil {
		return err
	}
	if err := hftBackend.InitBacktest(logCfgPath, true, absOutDir); err != nil {
		return err
	}
	btReleased := false
	defer func() {
		if !btReleased {
			btReleased = true
			_ = hftBackend.ReleaseBacktest()
		}
	}()
	if err := hftBackend.ConfigBacktest(absWTCfg, true); err != nil {
		return err
	}
	if spec.StartTime > 0 && spec.EndTime > 0 {
		if err := hftBackend.SetTimeRange(spec.StartTime, spec.EndTime); err != nil {
			return err
		}
	}
	if err := hftBackend.EnableTick(true); err != nil {
		return err
	}
	handle, err := hftBackend.InitHFTMocker(straName, false)
	if err != nil {
		return err
	}
	getCtx(handle)

	runErr := hftBackend.RunBacktest(true, false)
	if progress != nil {
		mu.Lock()
		stamp := lastTickStamp
		code := lastTickCode
		h := lastTickHandle
		mu.Unlock()
		if stamp != "" && code != "" {
			val := hftBackend.HFTGetPositionProfit(h, code)
			progress.add(stamp, val)
		}
		progress.flush()
	}
	btReleased = true
	relErr := hftBackend.ReleaseBacktest()

	mu.Lock()
	finalStats := stats
	finalFirstErr := firstErr
	mu.Unlock()

	var retErr error
	switch {
	case runErr != nil:
		retErr = runErr
	case finalFirstErr != nil:
		retErr = finalFirstErr
	case relErr != nil:
		retErr = relErr
	case !finalStats.BacktestEndReceived:
		retErr = errors.New("HFT backtest returned without EVENT_BACKTEST_END")
	case finalStats.TickEvents == 0:
		retErr = fmt.Errorf("no tick events delivered to HFT strategy (missing tick DSB or empty replay window): init_calls=%d backtest_end=%v",
			finalStats.InitCalls, finalStats.BacktestEndReceived)
	}

	sum := ghBacktestSummary{
		Engine:        "hft",
		PorterVersion: hftBackend.Version(),
		StrategyName:  straName,
		Handle:        handle,
		HFTStats:      &finalStats,
		OutDir:        absOutDir,
	}
	if retErr != nil {
		sum.Error = retErr.Error()
	}
	writeGHBacktestSummary(absOutDir, sum)
	return retErr
}
