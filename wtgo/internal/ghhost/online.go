package ghhost

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/registry"
)

// GHOnlineSpec configures a Guanheng-managed single- or multi-member online session.
type GHOnlineSpec struct {
	RuntimeDir      string                `json:"runtime_dir"`
	LibraryPath     string                `json:"library_path"`
	PrivateDir      string                `json:"private_dir"`
	GeneratedDir    string                `json:"generated_dir"`
	WTConfigPath    string                `json:"wt_config_path"`
	LogConfigPath   string                `json:"log_config_path"`
	CommodityFile   string                `json:"commodity_file"`
	StopRequestFile string                `json:"stop_request_file"`
	Writable        bool                  `json:"writable"`
	UseAllocation   bool                  `json:"use_allocation"`
	IPCAddr         string                `json:"ipc_addr"`
	IPCToken        string                `json:"ipc_token"`
	RunID             string                `json:"run_id,omitempty"`
	TraderCheckLib    string                `json:"trader_check_lib,omitempty"`
	TraderID          string                `json:"trader_id,omitempty"`
	SkipReleaseOnExit bool                  `json:"-"`
	Members           []registry.MemberSpec `json:"members"`
}

type ghOnlineSummary struct {
	Engine        string         `json:"engine"`
	PorterVersion string         `json:"porter_version"`
	Writable      bool           `json:"writable"`
	UseAllocation bool           `json:"use_allocation"`
	Members       []string       `json:"members"`
	StopReason    string         `json:"stop_reason"`
	CTAStats      *cta.HostStats `json:"cta_stats,omitempty"`
	HFTStats      *hft.Stats     `json:"hft_stats,omitempty"`
	UpdatedAt     string         `json:"updated_at"`
	Error         string         `json:"error,omitempty"`
}

type ctaMemberEntry struct {
	spec     registry.MemberSpec
	memberID string
	strategy cta.Strategy
	ctx      *host.GHCTAContext
}

type hftTurnMailbox struct {
	mu        sync.Mutex
	inTurn    bool
	queue     []func()
	onDropped func(int)
}

func canonicalAbs(path string) (string, error) {
	abs, err := filepath.Abs(path)
	if err != nil {
		return "", err
	}
	if resolved, rerr := filepath.EvalSymlinks(abs); rerr == nil {
		return resolved, nil
	}
	return abs, nil
}

func (m *hftTurnMailbox) run(fn func()) {
	m.mu.Lock()
	if m.inTurn {
		m.queue = append(m.queue, fn)
		m.mu.Unlock()
		return
	}
	m.inTurn = true
	m.mu.Unlock()
	completed := false
	defer func() {
		if completed {
			return
		}
		m.mu.Lock()
		dropped := len(m.queue)
		for i := range m.queue {
			m.queue[i] = nil
		}
		m.queue = nil
		m.inTurn = false
		cb := m.onDropped
		m.mu.Unlock()
		if dropped > 0 {
			fmt.Fprintf(os.Stderr, "WARN: hftTurnMailbox dropped %d queued callback(s) after panic\n", dropped)
			if cb != nil {
				cb(dropped)
			}
		}
	}()
	for {
		fn()
		m.mu.Lock()
		if len(m.queue) == 0 {
			m.inTurn = false
			completed = true
			m.mu.Unlock()
			return
		}
		fn = m.queue[0]
		m.queue[0] = nil
		m.queue = m.queue[1:]
		m.mu.Unlock()
	}
}

type hftMemberEntry struct {
	spec     registry.MemberSpec
	memberID string
	strategy hft.Strategy
	ctx      hft.Context
	mailbox  hftTurnMailbox
}

func expectedTraderLibName() string {
	if runtime.GOOS == "windows" {
		return "TraderQmtProxy.dll"
	}
	return "libTraderQmtProxy.so"
}

func validateManagedWTConfig(absWTCfg, absPrivateDir, absTraderCheckLib string, spec GHOnlineSpec) error {
	raw, err := os.ReadFile(absWTCfg)
	if err != nil {
		return fmt.Errorf("read wt config %s: %w", absWTCfg, err)
	}
	var cfg struct {
		Traders   []map[string]interface{} `json:"traders"`
		Executers []map[string]interface{} `json:"executers"`
	}
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return fmt.Errorf("parse wt config %s: %w", absWTCfg, err)
	}
	if spec.UseAllocation && (len(cfg.Traders) > 0 || len(cfg.Executers) > 0) {
		return fmt.Errorf("allocation mode forbids traders and executers in wt config (traders=%d executers=%d)", len(cfg.Traders), len(cfg.Executers))
	}
	if !spec.Writable && len(cfg.Executers) > 0 {
		return fmt.Errorf("read-only mode forbids executers in wt config (executers=%d)", len(cfg.Executers))
	}
	hasQmtProxy := false
	var qmtModules []string
	for i, tr := range cfg.Traders {
		modRaw, _ := tr["module"].(string)
		modTrim := strings.TrimSpace(modRaw)
		mod := strings.ToLower(modTrim)
		modBase := strings.ToLower(filepath.Base(strings.ReplaceAll(modTrim, `\`, "/")))
		isMocker := mod == "tradermocker"
		isQmtProxy := mod == "traderqmtproxy" ||
			modBase == "traderqmtproxy" ||
			modBase == "libtraderqmtproxy.so" ||
			modBase == "traderqmtproxy.dll"
		if !isMocker && !isQmtProxy {
			return fmt.Errorf("wt config traders[%d] module %q is forbidden (only TraderMocker or TraderQmtProxy allowed)", i, modRaw)
		}
		if isQmtProxy {
			hasQmtProxy = true
			qmtModules = append(qmtModules, modTrim)
			if !spec.Writable {
				if b, ok := tr["writes_enabled"].(bool); ok && b {
					return fmt.Errorf("wt config traders[%d] (TraderQmtProxy) writes_enabled=true is forbidden in read-only mode", i)
				}
				if s, ok := tr["writes_enabled"].(string); ok && strings.EqualFold(strings.TrimSpace(s), "true") {
					return fmt.Errorf("wt config traders[%d] (TraderQmtProxy) writes_enabled=true is forbidden in read-only mode", i)
				}
			}
		}
	}
	if spec.Writable && !spec.UseAllocation && hasQmtProxy {
		if strings.TrimSpace(spec.TraderCheckLib) == "" || strings.TrimSpace(spec.RunID) == "" {
			return errors.New("writable mode with TraderQmtProxy requires non-empty trader_check_lib and run_id")
		}
	}
	if hasQmtProxy && strings.TrimSpace(absTraderCheckLib) != "" {
		canonCheckLib, cerr := canonicalAbs(absTraderCheckLib)
		if cerr != nil {
			return fmt.Errorf("canonicalize trader_check_lib %s: %w", absTraderCheckLib, cerr)
		}
		if _, serr := os.Stat(canonCheckLib); serr != nil {
			return fmt.Errorf("trader_check_lib %q does not exist: %w", canonCheckLib, serr)
		}
		expectedLibName := expectedTraderLibName()
		base := filepath.Base(canonCheckLib)
		nameMatch := base == expectedLibName
		if runtime.GOOS == "windows" {
			nameMatch = strings.EqualFold(base, expectedLibName)
		}
		if !nameMatch {
			return fmt.Errorf("trader_check_lib filename %q does not match expected %q", base, expectedLibName)
		}
		for _, qmtMod := range qmtModules {
			var expectedWTPath string
			if strings.ContainsAny(qmtMod, `/\`) {
				normMod := filepath.FromSlash(strings.ReplaceAll(qmtMod, `\`, "/"))
				if filepath.IsAbs(normMod) {
					expectedWTPath = normMod
				} else {
					if strings.TrimSpace(absPrivateDir) == "" {
						return fmt.Errorf("private_dir is required to resolve relative trader module %q", qmtMod)
					}
					expectedWTPath = filepath.Join(absPrivateDir, normMod)
				}
			} else {
				if strings.TrimSpace(absPrivateDir) == "" {
					return fmt.Errorf("private_dir is required to resolve trader module %q", qmtMod)
				}
				expectedWTPath = filepath.Join(absPrivateDir, "traders", expectedLibName)
			}
			if _, serr := os.Stat(expectedWTPath); serr != nil {
				return fmt.Errorf("wt config trader module %q resolved to %q which does not exist: %w", qmtMod, expectedWTPath, serr)
			}
			canonWTPath, perr := canonicalAbs(expectedWTPath)
			if perr != nil {
				return fmt.Errorf("canonicalize wt config trader lib %s: %w", expectedWTPath, perr)
			}
			pathMatch := canonWTPath == canonCheckLib
			if runtime.GOOS == "windows" {
				pathMatch = strings.EqualFold(canonWTPath, canonCheckLib)
			}
			if !pathMatch {
				return fmt.Errorf("trader_check_lib %q does not match wt config trader lib %q", canonCheckLib, canonWTPath)
			}
		}
	}
	return nil
}

func resolveMemberID(m registry.MemberSpec) string {
	if id := strings.TrimSpace(m.MemberID); id != "" {
		return id
	}
	if id := strings.TrimSpace(m.InstanceName); id != "" {
		return id
	}
	return strings.TrimSpace(m.StrategyID)
}

func resolveOnlineEngine(members []registry.MemberSpec) (string, error) {
	if len(members) == 0 {
		return "", errors.New("gh_online requires at least one member")
	}
	var common string
	for i, m := range members {
		eng := strings.ToLower(strings.TrimSpace(m.Engine))
		if eng == "" {
			if registry.Has("cta", m.Entrypoint) {
				eng = "cta"
			} else if registry.Has("hft", m.Entrypoint) {
				eng = "hft"
			}
		}
		if eng != "cta" && eng != "hft" {
			return "", fmt.Errorf("member[%d] (%s) has unsupported engine %q", i, m.Entrypoint, m.Engine)
		}
		if common == "" {
			common = eng
		} else if eng != common {
			return "", fmt.Errorf("mixed engines in gh_online: %q and %q", common, eng)
		}
	}
	return common, nil
}

func writeGHOnlineSummary(privateDir string, sum ghOnlineSummary) {
	sum.UpdatedAt = time.Now().Format(time.RFC3339Nano)
	raw, err := json.MarshalIndent(sum, "", "  ")
	if err != nil {
		return
	}
	tmp := filepath.Join(privateDir, "gh_online_summary.json.tmp")
	dst := filepath.Join(privateDir, "gh_online_summary.json")
	if os.WriteFile(tmp, raw, 0o644) == nil {
		_ = os.Rename(tmp, dst)
	}
}

// RunManagedOnline runs a Guanheng-managed single- or multi-member CTA/HFT online host.
func RunManagedOnline(rt porter.OnlineBackend, spec GHOnlineSpec) (retErr error) {
	if rt == nil {
		return errors.New("nil OnlineBackend")
	}
	engine, err := resolveOnlineEngine(spec.Members)
	if err != nil {
		return err
	}
	if spec.UseAllocation && engine != "cta" {
		return errors.New("use_allocation is only supported for cta engine")
	}
	if strings.TrimSpace(spec.IPCAddr) == "" || strings.TrimSpace(spec.IPCToken) == "" {
		return errors.New("ipc_addr and ipc_token are required")
	}
	if strings.TrimSpace(spec.PrivateDir) == "" {
		return errors.New("private_dir is required")
	}
	if strings.TrimSpace(spec.WTConfigPath) == "" {
		return errors.New("wt_config_path is required")
	}

	absPrivateDir, err := filepath.Abs(spec.PrivateDir)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(absPrivateDir, 0o755); err != nil {
		return err
	}
	absGenDir := absPrivateDir
	if strings.TrimSpace(spec.GeneratedDir) != "" {
		absGenDir, err = filepath.Abs(spec.GeneratedDir)
		if err != nil {
			return err
		}
		if err := os.MkdirAll(absGenDir, 0o755); err != nil {
			return err
		}
	}
	absWTCfg, err := filepath.Abs(spec.WTConfigPath)
	if err != nil {
		return err
	}
	absStopFile := filepath.Join(absPrivateDir, "stop-request.json")
	if strings.TrimSpace(spec.StopRequestFile) != "" {
		absStopFile, err = filepath.Abs(spec.StopRequestFile)
		if err != nil {
			return err
		}
	}

	ipc, err := Dial(spec.IPCAddr, spec.IPCToken)
	if err != nil {
		return err
	}
	defer func() {
		if retErr != nil && !ipc.IsClosed() {
			_ = ipc.NotifyEvent("error", retErr.Error())
		}
		_ = ipc.Close()
	}()

	if strings.TrimSpace(spec.RuntimeDir) != "" {
		absRT, err := filepath.Abs(spec.RuntimeDir)
		if err != nil {
			return err
		}
		if err := host.VerifyRuntimeManifest(absRT); err != nil {
			return err
		}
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

	libPath, err := host.AbsLibraryIfRelativePath(spec.LibraryPath)
	if err != nil {
		return err
	}

	var absLogCfg string
	if strings.TrimSpace(spec.LogConfigPath) != "" {
		absLogCfg, err = filepath.Abs(spec.LogConfigPath)
		if err != nil {
			return err
		}
	}
	var absTraderCheckLib string
	if strings.TrimSpace(spec.TraderCheckLib) != "" {
		absTraderCheckLib, err = canonicalAbs(spec.TraderCheckLib)
		if err != nil {
			return err
		}
	}

	origWD, wdErr := os.Getwd()
	if err := os.Chdir(absPrivateDir); err != nil {
		return fmt.Errorf("chdir to private dir %s: %w", absPrivateDir, err)
	}
	if wdErr == nil {
		defer func() { _ = os.Chdir(origWD) }()
	}

	logCfgArg := "logcfg.yaml"
	if absLogCfg != "" {
		if rel, rerr := filepath.Rel(absPrivateDir, absLogCfg); rerr == nil {
			logCfgArg = rel
		} else {
			logCfgArg = absLogCfg
		}
	} else {
		if err := os.WriteFile(filepath.Join(absPrivateDir, logCfgArg), []byte(host.DefaultLogConfigYAML()), 0o644); err != nil {
			return err
		}
	}

	mode := cta.ModeOnlineReadOnly
	if spec.Writable {
		mode = cta.ModeOnlineSim
	}

	// Pre-build all member strategies before loading native runtime.
	var (
		ctaStras []cta.Strategy
		hftStras []hft.Strategy
		names    = make([]string, 0, len(spec.Members))
	)
	for _, m := range spec.Members {
		if engine == "cta" {
			s, berr := registry.BuildCTA(m)
			if berr != nil {
				return berr
			}
			ctaStras = append(ctaStras, s)
			name := strings.TrimSpace(m.InstanceName)
			if name == "" {
				name = s.Name()
			}
			names = append(names, name)
		} else {
			s, berr := registry.BuildHFT(m)
			if berr != nil {
				return berr
			}
			hftStras = append(hftStras, s)
			name := strings.TrimSpace(m.InstanceName)
			if name == "" {
				name = s.Name()
			}
			names = append(names, name)
		}
	}

	if err := validateManagedWTConfig(absWTCfg, absPrivateDir, absTraderCheckLib, spec); err != nil {
		return err
	}

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, os.Interrupt, syscall.SIGTERM)
	defer signal.Stop(sigCh)
	pollSignal := func() string {
		select {
		case sig := <-sigCh:
			return fmt.Sprintf("signal:%s", sig.String())
		default:
			return ""
		}
	}

	if err := rt.Load(libPath); err != nil {
		return err
	}

	checkTrader := !spec.UseAllocation && absTraderCheckLib != "" && strings.TrimSpace(spec.RunID) != ""
	var (
		gate                  host.GHGate
		porterInited          bool
		configDone            bool
		released              bool
		drainOnce             sync.Once
		traderStateMu         sync.Mutex
		desiredTraderState    int
		hasDesiredTraderState bool
		sentTraderState       int
		hasSentTraderState    bool
		traderStateCh         = make(chan struct{}, 1)
		traderStateStop       = make(chan struct{})
		traderStateStopOnce   sync.Once
		traderStateWG         sync.WaitGroup
		marketCh              = make(chan struct{}, 1)
		marketStop            = make(chan struct{})
		marketStopOnce        sync.Once
		marketWG              sync.WaitGroup
	)
	traderStateWG.Add(1)
	go func() {
		defer traderStateWG.Done()
		for {
			traderStateMu.Lock()
			desired := desiredTraderState
			hasDesired := hasDesiredTraderState
			sent := sentTraderState
			hasSent := hasSentTraderState
			traderStateMu.Unlock()

			if hasDesired && (!hasSent || desired != sent) {
				if err := ipc.NotifyEvent("trader_state", strconv.Itoa(desired)); err == nil {
					traderStateMu.Lock()
					sentTraderState = desired
					hasSentTraderState = true
					traderStateMu.Unlock()
					continue
				}
				timer := time.NewTimer(500 * time.Millisecond)
				select {
				case <-traderStateStop:
					timer.Stop()
					return
				case <-timer.C:
				}
				continue
			}

			select {
			case <-traderStateStop:
				return
			case <-traderStateCh:
			}
		}
	}()
	stopTraderStateWorker := func() {
		traderStateStopOnce.Do(func() {
			close(traderStateStop)
			traderStateWG.Wait()
		})
	}
	marketWG.Add(1)
	go func() {
		defer marketWG.Done()
		for {
			select {
			case <-marketStop:
				return
			case <-marketCh:
				_ = ipc.NotifyEvent("market", "")
			}
		}
	}()
	stopMarketWorker := func() {
		marketStopOnce.Do(func() {
			close(marketStop)
			marketWG.Wait()
		})
	}
	drainTrader := func() {
		if !configDone || !checkTrader {
			return
		}
		drainOnce.Do(func() {
			ok, derr := DrainTraderChannel(absTraderCheckLib, spec.RunID)
			if derr != nil {
				fmt.Fprintf(os.Stderr, "WARN: drain trader channel failed: %v\n", derr)
			}
			if nerr := ipc.NotifyEvent("trader_drained", strconv.FormatBool(ok)); nerr != nil {
				fmt.Fprintf(os.Stderr, "WARN: notify trader_drained failed: %v\n", nerr)
			}
		})
	}
	defer func() {
		gate.StopAndDrain()
		stopTraderStateWorker()
		stopMarketWorker()
		drainTrader()
		if porterInited && !released && !spec.SkipReleaseOnExit {
			released = true
			_ = rt.ReleasePorter()
		}
		_ = rt.Close()
	}()

	var (
		mu             sync.Mutex
		errMu          sync.Mutex
		firstErr       error
		ctaStats       cta.HostStats
		hftStats       hft.Stats
		initedHandles  = make(map[uint64]bool)
		initReadySent  bool
		lastMarketNano atomic.Int64
		ctaMembers     = make(map[uint64]*ctaMemberEntry)
		hftMembers     = make(map[uint64]*hftMemberEntry)
	)
	auditPath := filepath.Join(absPrivateDir, "audit_signals.jsonl")

	recordErr := func(e error) {
		if e == nil || (gate.IsStopping() && errors.Is(e, host.ErrHostAborted)) {
			return
		}
		errMu.Lock()
		if firstErr == nil {
			firstErr = e
		}
		errMu.Unlock()
	}
	hasFailed := func() bool {
		if gate.IsStopping() {
			return true
		}
		errMu.Lock()
		defer errMu.Unlock()
		return firstErr != nil
	}
	notifyTraderStateIfChanged := func(st int) {
		traderStateMu.Lock()
		desiredTraderState = st
		hasDesiredTraderState = true
		traderStateMu.Unlock()
		select {
		case traderStateCh <- struct{}{}:
		default:
		}
	}
	checkWriteAllowed := func() bool {
		if checkTrader {
			st, qerr := QueryTraderChannelState(absTraderCheckLib, spec.RunID)
			if qerr != nil || st <= 0 {
				notifyTraderStateIfChanged(st)
				return false
			}
			notifyTraderStateIfChanged(st)
			ok, aerr := ipc.AllowWriteWithState(st)
			if aerr != nil {
				recordErr(aerr)
				return false
			}
			return ok
		}
		ok, aerr := ipc.AllowWrite()
		if aerr != nil {
			recordErr(aerr)
			return false
		}
		return ok
	}
	emitMarket := func() {
		now := time.Now().UnixNano()
		prev := lastMarketNano.Load()
		if now-prev < int64(time.Second) {
			return
		}
		if lastMarketNano.CompareAndSwap(prev, now) {
			select {
			case marketCh <- struct{}{}:
			default:
			}
		}
	}
	markInited := func(h uint64) {
		if hasFailed() {
			return
		}
		mu.Lock()
		initedHandles[h] = true
		sendReady := !initReadySent && len(initedHandles) == len(spec.Members)
		if sendReady {
			initReadySent = true
		}
		mu.Unlock()
		if sendReady && !hasFailed() {
			_ = ipc.NotifyEvent("init_ready", "")
		}
	}
	writeAudit := func(memberID string, m cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
		host.AppendJSONL(auditPath, map[string]interface{}{
			"time":      time.Now().Format(time.RFC3339Nano),
			"member_id": memberID,
			"mode":      m.String(),
			"date":      d,
			"hm":        t,
			"op":        op,
			"code":      code,
			"qty":       qty,
			"tag":       tag,
			"limit":     lp,
			"stop":      sp,
			"blocked":   blocked,
		})
	}

	if engine == "cta" {
		cb := porter.Callbacks{
			OnEvent: func(evtID, _, _ uint32) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				if evtID == porter.EventBacktestEnd {
					mu.Lock()
					ctaStats.BacktestEndReceived = true
					mu.Unlock()
				}
			},
			OnPanic: recordErr,
			OnInit: func(h uint64) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				if hasFailed() {
					mu.Lock()
					ctaStats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				mu.Lock()
				ent := ctaMembers[h]
				if ent != nil {
					ctaStats.InitCalls++
				}
				mu.Unlock()
				if ent == nil {
					recordErr(fmt.Errorf("unknown CTA handle %d in OnInit", h))
					return
				}
				if e := ent.strategy.OnInit(ent.ctx.Context()); e != nil {
					recordErr(e)
					return
				}
				markInited(h)
			},
			OnSessionEvent: func(h uint64, curTDate uint32, isBegin bool) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				if hasFailed() {
					mu.Lock()
					ctaStats.SuppressedAfterError++
					mu.Unlock()
					return
				}
				mu.Lock()
				ent := ctaMembers[h]
				if ent != nil {
					if isBegin {
						ctaStats.SessionBeginCalls++
					} else {
						ctaStats.SessionEndCalls++
					}
				}
				mu.Unlock()
				if ent == nil {
					return
				}
				if isBegin {
					if e := ent.strategy.OnSessionBegin(ent.ctx.Context(), curTDate); e != nil {
						recordErr(e)
					}
				} else {
					if e := ent.strategy.OnSessionEnd(ent.ctx.Context(), curTDate); e != nil {
						recordErr(e)
					}
				}
			},
			OnTick: func(h uint64, stdCode string, tick cta.Tick) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := ctaMembers[h]
				mu.Unlock()
				if ent != nil {
					ent.ctx.HandleTickEvent(ent.strategy, stdCode, tick)
				}
			},
			OnBar: func(h uint64, stdCode, period string, bar cta.Bar) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := ctaMembers[h]
				mu.Unlock()
				if ent != nil {
					ent.ctx.HandleBarEvent(ent.strategy, stdCode, period, bar)
				}
			},
			OnCalculate: func(h uint64, curDate, curTime uint32) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := ctaMembers[h]
				mu.Unlock()
				if ent != nil {
					ent.ctx.HandleCalculate(ent.strategy, curDate, curTime)
				}
			},
			OnCondTriggered: func(h uint64, stdCode string, target, price float64, userTag string) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := ctaMembers[h]
				mu.Unlock()
				if ent != nil {
					ent.ctx.HandleCondTriggered(ent.strategy, stdCode, target, price, userTag)
				}
			},
		}
		if err := rt.RegisterCTACallbacks(cb); err != nil {
			return err
		}
		if err := rt.InitPorter(logCfgArg, true, absGenDir); err != nil {
			return err
		}
		porterInited = true
		if err := rt.ConfigPorter(absWTCfg, true); err != nil {
			return err
		}
		configDone = true

		for i, m := range spec.Members {
			stra := ctaStras[i]
			instName := names[i]
			memberID := resolveMemberID(m)
			allocCode := registry.PrimaryCode(m)
			if spec.UseAllocation && strings.TrimSpace(allocCode) == "" {
				return fmt.Errorf("allocation member %q must specify a primary instrument code", memberID)
			}
			memberMode := mode
			if m.ObserveOnly {
				memberMode = cta.ModeOnlineReadOnly
			}

			h, cerr := rt.CreateCTAContext(instName, m.Slippage)
			if cerr != nil {
				return cerr
			}

			hooks := host.GHContextHooks{
				OnMarket: emitMarket,
				OnDecisionBlocked: func(op, stdCode string, qty float64, reason string) {
					_ = ipc.NotifyEvent("decision_blocked", fmt.Sprintf("%s:%s:%s", memberID, op, reason))
				},
				OnAudit: func(rm cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
					writeAudit(memberID, rm, d, t, op, code, qty, tag, lp, sp, blocked)
					if !blocked && !spec.UseAllocation {
						if err := ipc.NotifyEvent("decision_submitted", memberID); err != nil {
							recordErr(err)
						}
					}
				},
			}
			if spec.Writable && spec.UseAllocation && !m.ObserveOnly {
				// AllowWriteFn is intentionally omitted in Go allocation mode: wt.json forbids
				// traders/executers so Go never submits orders directly to WtPorter, and Python's
				// AllocationBatchCoordinator enforces heartbeat.allow_write before writing to PaperChannel.
				hooks.AllocMode = true
				hooks.AllocCode = allocCode
				hooks.OnMainBarsReady = func() {
					if err := ipc.AllocReady(memberID); err != nil {
						recordErr(err)
					}
				}
				hooks.AllocPosFn = func(stdCode string) float64 {
					shares, perr := ipc.AllocPosition(memberID, stdCode)
					if perr != nil {
						recordErr(perr)
						return 0
					}
					return shares
				}
				hooks.OnCalcEndFn = func(curDate, curTime uint32, skipped bool, calcErr error, targetShares *int, lastClose float64, lastBarLabel uint64, mainReady bool) {
					if skipped {
						if serr := ipc.AllocReportSkipped(memberID, curDate, curTime, lastBarLabel); serr != nil {
							recordErr(serr)
						}
						_ = ipc.NotifyEvent("decision_skipped", memberID)
						return
					}
					if calcErr != nil {
						if serr := ipc.AllocReportSkipped(memberID, curDate, curTime, lastBarLabel); serr != nil {
							fmt.Fprintf(os.Stderr, "WARN: alloc_report_skipped failed after calc error for %s: %v\n", memberID, serr)
						}
						return
					}
					// Python's GoOnlineIPCServer calls heartbeat.decision('evaluated') on each accepted alloc_report_turn.
					if rerr := ipc.AllocReportTurn(AllocTurnReport{
						MemberID:      memberID,
						TradingDay:    curDate,
						WTTime:        curTime,
						BarLabel:      lastBarLabel,
						Price:         lastClose,
						TargetShares:  targetShares,
						MainBarsReady: mainReady,
					}); rerr != nil {
						recordErr(rerr)
						return
					}
				}
			} else if spec.Writable && !spec.UseAllocation && !m.ObserveOnly {
				hooks.AllowWriteFn = checkWriteAllowed
				hooks.OnCalcEndFn = func(curDate, curTime uint32, skipped bool, _ error, _ *int, _ float64, _ uint64, _ bool) {
					if skipped {
						_ = ipc.NotifyEvent("decision_skipped", memberID)
					}
				}
			} else {
				hooks.OnCalcEndFn = func(curDate, curTime uint32, skipped bool, _ error, _ *int, _ float64, _ uint64, _ bool) {
					if skipped {
						_ = ipc.NotifyEvent("decision_skipped", memberID)
					}
				}
			}

			gctx := host.NewGHOnlineCTAContext(h, memberMode, rt, &mu, &ctaStats, rules, recordErr, hasFailed, hooks)
			mu.Lock()
			ctaMembers[h] = &ctaMemberEntry{
				spec:     m,
				memberID: memberID,
				strategy: stra,
				ctx:      gctx,
			}
			mu.Unlock()
		}
	} else {
		traderID := strings.TrimSpace(spec.TraderID)
		if traderID == "" {
			traderID = "sim_mocker"
		}
		cb := porter.Callbacks{
			OnPanic: recordErr,
			OnInit: func(h uint64) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					recordErr(fmt.Errorf("unknown HFT handle %d in OnInit", h))
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.InitCalls++
					mu.Unlock()
					if e := ent.strategy.OnInit(ent.ctx); e != nil {
						recordErr(e)
						return
					}
					markInited(h)
				})
			},
			OnSessionEvent: func(h uint64, d uint32, isBegin bool) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					if isBegin {
						hftStats.SessionBeginCalls++
					} else {
						hftStats.SessionEndCalls++
					}
					mu.Unlock()
					if isBegin {
						recordErr(ent.strategy.OnSessionBegin(ent.ctx, d))
					} else {
						recordErr(ent.strategy.OnSessionEnd(ent.ctx, d))
					}
				})
			},
			OnTick: func(h uint64, code string, tk cta.Tick) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					emitMarket()
					mu.Lock()
					hftStats.TickEvents++
					mu.Unlock()
					recordErr(ent.strategy.OnTick(ent.ctx, code, tk))
				})
			},
			OnBar: func(h uint64, code, p string, b cta.Bar) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					emitMarket()
					mu.Lock()
					hftStats.BarEvents++
					mu.Unlock()
					recordErr(ent.strategy.OnBar(ent.ctx, code, p, b))
				})
			},
			OnHftChannel: func(h uint64, tr string, evt uint32) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					if evt == porter.ChnlEventReady {
						hftStats.ChannelReadyEvents++
					} else {
						hftStats.ChannelLostEvents++
					}
					mu.Unlock()
					if evt == porter.ChnlEventReady {
						recordErr(ent.strategy.OnChannelReady(ent.ctx, tr))
					} else {
						recordErr(ent.strategy.OnChannelLost(ent.ctx, tr))
					}
				})
			},
			OnHftEntrust: func(h uint64, lid uint32, code string, ok bool, msg, tag string) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.EntrustEvents++
					mu.Unlock()
					recordErr(ent.strategy.OnEntrust(ent.ctx, lid, code, ok, msg, tag))
				})
			},
			OnHftOrder: func(h uint64, lid uint32, code string, isBuy bool, tq, lq, px float64, cnl bool, tag string) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.OrderEvents++
					mu.Unlock()
					recordErr(ent.strategy.OnOrder(ent.ctx, lid, code, isBuy, tq, lq, px, cnl, tag))
				})
			},
			OnHftTrade: func(h uint64, lid uint32, code string, isBuy bool, vol, px float64, tag string) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.TradeEvents++
					mu.Unlock()
					recordErr(ent.strategy.OnTrade(ent.ctx, lid, code, isBuy, vol, px, tag))
				})
			},
			OnHftPos: func(h uint64, code string, isLong bool, pv, pa, nv, na float64) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.PositionEvents++
					mu.Unlock()
					if ps, ok := ent.strategy.(hft.PositionAwareStrategy); ok {
						recordErr(ps.OnPosition(ent.ctx, code, isLong, pv, pa, nv, na))
					}
				})
			},
			OnOrdQue: func(h uint64, code string, q cta.OrdQue) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.OrdQueEvents++
					mu.Unlock()
					if l2, ok := ent.strategy.(hft.L2Strategy); ok {
						recordErr(l2.OnOrdQue(ent.ctx, code, q))
					}
				})
			},
			OnOrdDtl: func(h uint64, code string, d cta.OrdDtl) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.OrdDtlEvents++
					mu.Unlock()
					if l2, ok := ent.strategy.(hft.L2Strategy); ok {
						recordErr(l2.OnOrdDtl(ent.ctx, code, d))
					}
				})
			},
			OnTrans: func(h uint64, code string, x cta.Trans) {
				if !gate.Enter() {
					return
				}
				defer gate.Leave()
				mu.Lock()
				ent := hftMembers[h]
				mu.Unlock()
				if ent == nil {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
					}
					return
				}
				ent.mailbox.run(func() {
					if hasFailed() {
						mu.Lock()
						hftStats.SuppressedAfterError++
						mu.Unlock()
						return
					}
					mu.Lock()
					hftStats.TransEvents++
					mu.Unlock()
					if l2, ok := ent.strategy.(hft.L2Strategy); ok {
						recordErr(l2.OnTrans(ent.ctx, code, x))
					}
				})
			},
		}
		if err := rt.RegisterHFTCallbacks(cb); err != nil {
			return err
		}
		if err := rt.InitPorter(logCfgArg, true, absGenDir); err != nil {
			return err
		}
		porterInited = true
		if err := rt.ConfigPorter(absWTCfg, true); err != nil {
			return err
		}
		configDone = true

		for i, m := range spec.Members {
			stra := hftStras[i]
			instName := names[i]
			memberID := resolveMemberID(m)
			memberMode := mode
			if m.ObserveOnly {
				memberMode = cta.ModeOnlineReadOnly
			}

			h, cerr := rt.CreateHFTContext(instName, traderID, true, m.Slippage)
			if cerr != nil {
				return cerr
			}
			hooks := host.GHHFTHooks{
				OnDecisionBlocked: func(op, stdCode string, qty float64, reason string) {
					_ = ipc.NotifyEvent("decision_blocked", fmt.Sprintf("%s:%s:%s", memberID, op, reason))
				},
				OnAudit: func(rm cta.RunMode, d, t uint32, op, code string, qty float64, tag string, lp, sp float64, blocked bool) {
					writeAudit(memberID, rm, d, t, op, code, qty, tag, lp, sp, blocked)
					if !blocked {
						if err := ipc.NotifyEvent("decision_submitted", memberID); err != nil {
							recordErr(err)
						}
					}
				},
			}
			if spec.Writable && !m.ObserveOnly {
				hooks.AllowWriteFn = checkWriteAllowed
			}
			hctx := host.NewGHOnlineHFTContext(h, memberMode, rt, &mu, &hftStats, rules, hasFailed, hooks)
			mu.Lock()
			hftMembers[h] = &hftMemberEntry{
				spec:     m,
				memberID: memberID,
				strategy: stra,
				ctx:      hctx,
				mailbox: hftTurnMailbox{
					onDropped: func(dropped int) {
						mu.Lock()
						hftStats.SuppressedAfterError += dropped
						mu.Unlock()
					},
				},
			}
			mu.Unlock()
		}
	}

	traderState := 0
	if checkTrader {
		st, qerr := QueryTraderChannelState(absTraderCheckLib, spec.RunID)
		if qerr != nil || st < 0 {
			return fmt.Errorf("未加载本次运行的交易插件 (state=%d err=%v)", st, qerr)
		}
		traderState = st
		traderStateMu.Lock()
		sentTraderState = st
		hasSentTraderState = true
		traderStateMu.Unlock()
	}
	stopReason := pollSignal()
	if stopReason == "" {
		if _, serr := os.Stat(absStopFile); serr == nil {
			stopReason = "stop_request_file"
		}
	}
	if stopReason == "" {
		beforeDone := make(chan error, 1)
		go func() {
			beforeDone <- ipc.BeforeRun(traderState)
		}()
		preTicker := time.NewTicker(50 * time.Millisecond)
		for stopReason == "" {
			select {
			case berr := <-beforeDone:
				preTicker.Stop()
				if berr != nil {
					return berr
				}
				beforeDone = nil
			case sig := <-sigCh:
				stopReason = fmt.Sprintf("signal:%s", sig.String())
			case <-preTicker.C:
				if _, serr := os.Stat(absStopFile); serr == nil {
					stopReason = "stop_request_file"
				}
			}
			if beforeDone == nil {
				break
			}
		}
		if beforeDone != nil {
			preTicker.Stop()
			_ = ipc.Close()
			<-beforeDone
		} else if sr := pollSignal(); sr != "" {
			stopReason = sr
		} else if _, serr := os.Stat(absStopFile); serr == nil {
			stopReason = "stop_request_file"
		}
	}
	if stopReason == "" {
		if err := rt.RunPorter(true); err != nil {
			return err
		}
		if hasFailed() {
			stopReason = "callback_error"
		} else {
			_ = ipc.NotifyEvent("running", "")
		}

		ticker := time.NewTicker(50 * time.Millisecond)
		defer ticker.Stop()

		tickCount := 0
		for stopReason == "" {
			select {
			case sig := <-sigCh:
				stopReason = fmt.Sprintf("signal:%s", sig.String())
			case <-ticker.C:
				tickCount++
				if checkTrader && tickCount%4 == 0 {
					if st, qerr := QueryTraderChannelState(absTraderCheckLib, spec.RunID); qerr == nil {
						notifyTraderStateIfChanged(st)
					}
				}
				if _, serr := os.Stat(absStopFile); serr == nil {
					stopReason = "stop_request_file"
				} else if hasFailed() {
					stopReason = "callback_error"
				} else if ipc.IsClosed() {
					stopReason = "ipc_disconnected"
				}
			}
		}
	}

	gate.StopAndDrain()
	stopTraderStateWorker()
	stopMarketWorker()
	drainTrader()
	if porterInited && !released && !spec.SkipReleaseOnExit {
		released = true
		_ = rt.ReleasePorter()
	}

	errMu.Lock()
	finalErr := firstErr
	errMu.Unlock()
	mu.Lock()
	sum := ghOnlineSummary{
		Engine:        engine,
		PorterVersion: rt.Version(),
		Writable:      spec.Writable,
		UseAllocation: spec.UseAllocation,
		Members:       names,
		StopReason:    stopReason,
	}
	if engine == "cta" {
		s := ctaStats
		sum.CTAStats = &s
	} else {
		s := hftStats
		sum.HFTStats = &s
	}
	if finalErr != nil {
		sum.Error = finalErr.Error()
	}
	mu.Unlock()

	writeGHOnlineSummary(absPrivateDir, sum)
	return finalErr
}
