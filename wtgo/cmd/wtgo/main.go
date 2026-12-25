package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"wondertrader/wtgo/internal/abi"
	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/parity"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/strategies/dualthrust"
	"wondertrader/wtgo/strategies/macdcross"
	"wondertrader/wtgo/strategies/probe"
	"wondertrader/wtgo/strategies/signallab"
)

type runSpec struct {
	Strategy        string     `json:"strategy"` // "signallab", "dualthrust", "probe"
	StrategyName    string     `json:"strategy_name"`
	Code            string     `json:"code"`
	Period          string     `json:"period"`
	BarCnt          uint32     `json:"bar_cnt"`
	Rule            string     `json:"rule,omitempty"`
	Days            int        `json:"days,omitempty"`
	K1              float64    `json:"k1,omitempty"`
	K2              float64    `json:"k2,omitempty"`
	IsForStk        bool       `json:"is_for_stk,omitempty"`
	Lot             float64    `json:"lot,omitempty"`
	Fast            int        `json:"fast,omitempty"`
	Slow            int        `json:"slow,omitempty"`
	Signal          int        `json:"signal,omitempty"`
	SMAWin          int        `json:"sma_win,omitempty"`
	EMAWin          int        `json:"ema_win,omitempty"`
	FailOnCalcN     int        `json:"fail_on_calc_n,omitempty"`
	PanicOnCalcN    int        `json:"panic_on_calc_n,omitempty"`
	SubmitOnCalc    bool       `json:"submit_on_calc,omitempty"`
	StorageDir      string     `json:"storage_dir"`
	CommodityFile   string     `json:"commodity_file"`
	ContractFile    string     `json:"contract_file"`
	SessionFile     string     `json:"session_file"`
	HolidayFile     string     `json:"holiday_file"`
	FeesFile        string     `json:"fees_file"`
	AdjFactorFile   string     `json:"adj_factor_file,omitempty"`
	StartTime       uint64     `json:"stime"`
	EndTime         uint64     `json:"etime"`
	Slippage        int32      `json:"slippage"`
	RatioSlippage   bool       `json:"ratio_slippage"`
	EnableTick      bool       `json:"enable_tick"`
	Mode            string     `json:"mode,omitempty"` // "readonly" or "sim"
	UseExtParser    bool       `json:"use_ext_parser,omitempty"`
	UseExtExecuter  bool       `json:"use_ext_executer,omitempty"`
	ParserID        string     `json:"parser_id,omitempty"`
	ExecuterID      string     `json:"executer_id,omitempty"`
	MaxRunSeconds   int        `json:"max_run_seconds,omitempty"`
	RawTraderModule string     `json:"trader_module,omitempty"`
	ReplayTicks     []cta.Tick `json:"replay_ticks,omitempty"`
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintf(os.Stderr, "usage: wtgo <abi-check|backtest|compare|online|stop|hft-backtest|hft-online|sel-backtest|sel-online|report|data|mq|servo|exec|dt-porter|trader-dump|optimize|hotpick|fetch|screen|list-strategies|gh-backtest|gh-online> [flags]\n")
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "abi-check":
		err = cmdAbiCheck(os.Args[2:])
	case "backtest":
		err = cmdBacktest(os.Args[2:])
	case "compare":
		err = cmdCompare(os.Args[2:])
	case "online":
		err = cmdOnline(os.Args[2:])
	case "stop":
		err = cmdStop(os.Args[2:])
	case "hft-backtest":
		err = cmdHFTBacktest(os.Args[2:])
	case "hft-online":
		err = cmdHFTOnline(os.Args[2:])
	case "sel-backtest":
		err = cmdSELBacktest(os.Args[2:])
	case "sel-online":
		err = cmdSELOnline(os.Args[2:])
	case "report":
		err = cmdReport(os.Args[2:])
	case "data":
		err = cmdData(os.Args[2:])
	case "mq":
		err = cmdMQ(os.Args[2:])
	case "servo":
		err = cmdServo(os.Args[2:])
	case "exec":
		err = cmdExec(os.Args[2:])
	case "dt-porter":
		err = cmdDtPorter(os.Args[2:])
	case "trader-dump":
		err = cmdTraderDump(os.Args[2:])
	case "optimize":
		err = cmdOptimize(os.Args[2:])
	case "hotpick":
		err = cmdHotPick(os.Args[2:])
	case "fetch":
		err = cmdFetch(os.Args[2:])
	case "screen":
		err = cmdScreen(os.Args[2:])
	case "list-strategies":
		err = cmdListStrategies(os.Args[2:])
	case "gh-backtest":
		err = cmdGHBacktest(os.Args[2:])
	case "gh-online":
		err = cmdGHOnline(os.Args[2:])
	default:
		err = fmt.Errorf("unknown subcommand %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", err)
		os.Exit(1)
	}
}

func resolveSpecPaths(ptrs ...*string) error {
	for _, p := range ptrs {
		if strings.TrimSpace(*p) == "" {
			continue
		}
		abs, err := filepath.Abs(*p)
		if err != nil {
			return err
		}
		*p = abs
	}
	return nil
}

func defaultBtPorterLib(runtimeDir string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(runtimeDir, "WtBtPorter.dll")
	}
	return filepath.Join(runtimeDir, "libWtBtPorter.so")
}

func defaultRtPorterLib(runtimeDir string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(runtimeDir, "WtPorter.dll")
	}
	return filepath.Join(runtimeDir, "libWtPorter.so")
}

func defaultAbiProbe(runtimeDir string) string {
	name := "WtAbiProbe"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	return filepath.Join(runtimeDir, "tests", name)
}

func cmdAbiCheck(args []string) error {
	fs := flag.NewFlagSet("abi-check", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" {
		return fmt.Errorf("--runtime is required")
	}
	absRuntime, err := filepath.Abs(*runtimeDir)
	if err != nil {
		return err
	}
	if err := host.VerifyRuntimeManifest(absRuntime); err != nil {
		return err
	}
	probeBin := defaultAbiProbe(absRuntime)
	cmd := exec.Command(probeBin)
	if runtime.GOOS == "linux" {
		cmd.Env = append(os.Environ(), "LD_LIBRARY_PATH="+absRuntime+":"+os.Getenv("LD_LIBRARY_PATH"))
	} else if runtime.GOOS == "windows" {
		cmd.Env = append(os.Environ(), "PATH="+absRuntime+";"+os.Getenv("PATH"))
	}
	out, err := cmd.Output()
	if err != nil {
		return fmt.Errorf("run %s: %w", probeBin, err)
	}
	if err := abi.VerifyAgainstProbeOutput(string(out)); err != nil {
		return err
	}
	barSz, tickSz, trnSz, dtlSz, queSz, ctxSz := porter.BridgeSizes()
	wantCtxSz := 8
	if runtime.GOOS == "windows" {
		wantCtxSz = 4
	}
	if barSz != abi.WTSBarStructSize ||
		tickSz != abi.WTSTickStructSize ||
		trnSz != abi.WTSTransStructSize ||
		dtlSz != abi.WTSOrdDtlStructSize ||
		queSz != abi.WTSOrdQueStructSize ||
		ctxSz != wantCtxSz {
		return fmt.Errorf(
			"CGO bridge struct size mismatch: got (bar=%d,tick=%d,trans=%d,orddtl=%d,ordque=%d,ctx_handler=%d), want (bar=%d,tick=%d,trans=%d,orddtl=%d,ordque=%d,ctx_handler=%d)",
			barSz, tickSz, trnSz, dtlSz, queSz, ctxSz,
			abi.WTSBarStructSize, abi.WTSTickStructSize, abi.WTSTransStructSize, abi.WTSOrdDtlStructSize, abi.WTSOrdQueStructSize, wantCtxSz,
		)
	}
	fmt.Printf("PASS abi-check | runtime=%s | abi_revision=%d | cgo_sizes=(bar=%d,tick=%d,trans=%d,orddtl=%d,ordque=%d,ctx_handler=%d)\n",
		absRuntime, abi.ExpectedABIRevision, barSz, tickSz, trnSz, dtlSz, queSz, ctxSz)
	return nil
}

func buildStrategy(spec runSpec) (cta.Strategy, *probe.Strategy, error) {
	switch spec.Strategy {
	case "signallab":
		s, err := signallab.New(signallab.Config{
			Name:   spec.StrategyName,
			Code:   spec.Code,
			Rule:   spec.Rule,
			Window: spec.Days,
			Period: spec.Period,
			BarCnt: spec.BarCnt,
			Lot:    spec.Lot,
		})
		return s, nil, err
	case "dualthrust":
		s, err := dualthrust.New(dualthrust.Config{
			Name:     spec.StrategyName,
			Code:     spec.Code,
			Period:   spec.Period,
			BarCnt:   spec.BarCnt,
			Days:     spec.Days,
			K1:       spec.K1,
			K2:       spec.K2,
			IsForStk: spec.IsForStk,
			Lot:      spec.Lot,
		})
		return s, nil, err
	case "macdcross":
		s, err := macdcross.New(macdcross.Config{
			Name:   spec.StrategyName,
			Code:   spec.Code,
			Period: spec.Period,
			BarCnt: spec.BarCnt,
			Fast:   spec.Fast,
			Slow:   spec.Slow,
			Signal: spec.Signal,
			SMAWin: spec.SMAWin,
			EMAWin: spec.EMAWin,
			Lot:    spec.Lot,
		})
		return s, nil, err
	case "probe":
		s, err := probe.New(probe.Config{
			Name:         spec.StrategyName,
			Code:         spec.Code,
			Period:       spec.Period,
			BarCnt:       spec.BarCnt,
			FailOnCalcN:  spec.FailOnCalcN,
			PanicOnCalcN: spec.PanicOnCalcN,
			SubmitOnCalc: spec.SubmitOnCalc,
		})
		return s, s, err
	default:
		return nil, nil, fmt.Errorf("unknown strategy %q", spec.Strategy)
	}
}

func cmdBacktest(args []string) error {
	fs := flag.NewFlagSet("backtest", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON run spec")
	outDir := fs.String("out", "", "path to isolated output directory")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}

	absRuntime, err := filepath.Abs(*runtimeDir)
	if err != nil {
		return err
	}
	absOut, err := filepath.Abs(*outDir)
	if err != nil {
		return err
	}
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec runSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.AdjFactorFile,
	); err != nil {
		return err
	}

	strategy, probeStra, err := buildStrategy(spec)
	if err != nil {
		return err
	}
	backend, err := porter.NewNativeBackend()
	if err != nil {
		return err
	}

	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	cfg := host.BacktestConfig{
		LibraryPath:    defaultBtPorterLib(absRuntime),
		RuntimeDir:     absRuntime,
		OutDir:         absOut,
		StorageDir:     spec.StorageDir,
		CommodityFile:  spec.CommodityFile,
		ContractFile:   spec.ContractFile,
		SessionFile:    spec.SessionFile,
		HolidayFile:    spec.HolidayFile,
		FeesFile:       spec.FeesFile,
		AdjFactorFile:  spec.AdjFactorFile,
		StartTime:      spec.StartTime,
		EndTime:        spec.EndTime,
		Slippage:       spec.Slippage,
		RatioSlippage:  spec.RatioSlippage,
		PersistData:    true,
		EnableTick:     spec.EnableTick,
		CommodityRules: rules,
	}

	res, runErr := host.RunBacktest(backend, cfg, strategy)
	if probeStra != nil {
		if verr := probeStra.VerifyRetained(); verr != nil && runErr == nil {
			runErr = verr
		}
		repData, _ := json.MarshalIndent(probeStra.Report(), "", "  ")
		_ = os.WriteFile(filepath.Join(absOut, "probe_report.json"), repData, 0o644)
	}

	summary := struct {
		Result host.BacktestResult `json:"result"`
		Error  string              `json:"error,omitempty"`
	}{
		Result: res,
	}
	if runErr != nil {
		summary.Error = runErr.Error()
	}
	sumData, _ := json.MarshalIndent(summary, "", "  ")
	_ = os.WriteFile(filepath.Join(absOut, "host_summary.json"), sumData, 0o644)

	if runErr != nil {
		return runErr
	}
	fmt.Printf("PASS backtest | strategy=%s | porter=%q | calcs=%d | bars=%d | targets=%d | out=%s\n",
		res.StrategyName, res.PorterVersion, res.Stats.CalcCalls, res.Stats.BarEventsAccepted, res.Stats.TargetSubmissions, res.StrategyOut)
	return nil
}

func cmdOnline(args []string) error {
	fs := flag.NewFlagSet("online", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON run spec")
	outDir := fs.String("out", "", "path to isolated output directory")
	modeFlag := fs.String("mode", "", "override mode: readonly or sim")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}

	absRuntime, err := filepath.Abs(*runtimeDir)
	if err != nil {
		return err
	}
	absOut, err := filepath.Abs(*outDir)
	if err != nil {
		return err
	}
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec runSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.AdjFactorFile,
	); err != nil {
		return err
	}
	if *modeFlag != "" {
		spec.Mode = *modeFlag
	}
	if spec.Mode == "" {
		spec.Mode = "readonly"
	}

	strategy, _, err := buildStrategy(spec)
	if err != nil {
		return err
	}
	rt, err := porter.NewNativeOnlineBackend()
	if err != nil {
		return err
	}

	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	cfg := host.OnlineCTAConfig{
		LibraryPath:     defaultRtPorterLib(absRuntime),
		RuntimeDir:      absRuntime,
		OutDir:          absOut,
		StorageDir:      spec.StorageDir,
		CommodityFile:   spec.CommodityFile,
		ContractFile:    spec.ContractFile,
		SessionFile:     spec.SessionFile,
		HolidayFile:     spec.HolidayFile,
		FeesFile:        spec.FeesFile,
		Mode:            spec.Mode,
		Slippage:        spec.Slippage,
		UseExtParser:    spec.UseExtParser,
		UseExtExecuter:  spec.UseExtExecuter,
		ParserID:        spec.ParserID,
		ExecuterID:      spec.ExecuterID,
		MaxRunSeconds:   spec.MaxRunSeconds,
		RawTraderModule: spec.RawTraderModule,
		ReplayTicks:     spec.ReplayTicks,
		CommodityRules:  rules,
	}

	res, runErr := host.RunOnlineCTA(rt, cfg, strategy)
	sumData, _ := json.MarshalIndent(res, "", "  ")
	_ = os.WriteFile(filepath.Join(absOut, "online_summary.json"), sumData, 0o644)

	if runErr != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", runErr)
		host.ForceExit(1)
	}
	fmt.Printf("PASS online | mode=%s | strategy=%s | porter=%q | init=%d | exec_cmds=%d | status=%s\n",
		res.Status.Mode, res.Status.StrategyName, res.Status.PorterVersion, res.Status.Stats.InitCalls, res.Status.ExecCommands, res.StatusPath)
	host.ForceExit(0)
	return nil
}

func cmdStop(args []string) error {
	fs := flag.NewFlagSet("stop", flag.ContinueOnError)
	outDir := fs.String("out", "", "path to running instance output directory")
	reason := fs.String("reason", "cli_stop", "stop reason")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *outDir == "" {
		return fmt.Errorf("--out is required")
	}
	absOut, err := filepath.Abs(*outDir)
	if err != nil {
		return err
	}
	reqPath := filepath.Join(absOut, "stop-request.json")
	payload, _ := json.MarshalIndent(map[string]string{
		"requested_at": time.Now().Format(time.RFC3339Nano),
		"reason":       *reason,
	}, "", "  ")
	if err := os.WriteFile(reqPath, payload, 0o644); err != nil {
		return err
	}
	fmt.Printf("PASS stop | request=%s\n", reqPath)
	return nil
}

func cmdCompare(args []string) error {
	fs := flag.NewFlagSet("compare", flag.ContinueOnError)
	goOut := fs.String("go-out", "", "Go strategy output dir")
	wtpyOut := fs.String("wtpy-out", "", "wtpy strategy output dir")
	tol := fs.Float64("tol", 1e-6, "float tolerance")
	reqTrades := fs.Bool("require-trades", false, "require non-empty signals.csv and trades.csv")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *goOut == "" || *wtpyOut == "" {
		return fmt.Errorf("--go-out and --wtpy-out are required")
	}
	rep, err := parity.CompareDirs(*goOut, *wtpyOut, *tol, *reqTrades)
	if err != nil {
		return err
	}
	out, _ := json.MarshalIndent(rep, "", "  ")
	fmt.Println(string(out))
	if !rep.Matched {
		return fmt.Errorf("parity mismatch (%d diffs)", len(rep.Diffs))
	}
	return nil
}
