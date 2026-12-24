package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/internal/report"
	"wondertrader/wtgo/internal/tools"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/strategies/hftdemo"
	"wondertrader/wtgo/strategies/seldemo"
)

type hftRunSpec struct {
	StrategyName    string     `json:"strategy_name"`
	Code            string     `json:"code"`
	ExpSecs         int        `json:"expsecs"`
	Offset          int        `json:"offset"`
	Freq            int        `json:"freq"`
	PriceTick       float64    `json:"pricetick"`
	Lot             float64    `json:"lot"`
	SubL2           bool       `json:"sub_l2,omitempty"`
	StorageDir      string     `json:"storage_dir"`
	CommodityFile   string     `json:"commodity_file"`
	ContractFile    string     `json:"contract_file"`
	SessionFile     string     `json:"session_file"`
	HolidayFile     string     `json:"holiday_file"`
	FeesFile        string     `json:"fees_file"`
	HotFile         string     `json:"hot_file,omitempty"`
	ReplayerMode    string     `json:"replayer_mode,omitempty"`
	SessionName     string     `json:"session_name,omitempty"`
	StartTime       uint64     `json:"stime"`
	EndTime         uint64     `json:"etime"`
	Mode            string     `json:"mode,omitempty"`
	TraderID        string     `json:"trader_id,omitempty"`
	Slippage        int32      `json:"slippage"`
	UseExtParser    bool       `json:"use_ext_parser,omitempty"`
	MaxRunSeconds   int        `json:"max_run_seconds,omitempty"`
	RawTraderModule string     `json:"trader_module,omitempty"`
	ReplayTicks     []cta.Tick `json:"replay_ticks,omitempty"`
}

type selRunSpec struct {
	StrategyName    string   `json:"strategy_name"`
	Codes           []string `json:"codes"`
	Period          string   `json:"period"`
	Window          uint32   `json:"window"`
	Lot             float64  `json:"lot"`
	Date            uint32   `json:"date"`
	Time            uint32   `json:"time"`
	SelPeriod       string   `json:"sel_period"` // "d", "w", "m", "y"
	TrdTpl          string   `json:"trdtpl"`
	Session         string   `json:"session"`
	StorageDir      string   `json:"storage_dir"`
	CommodityFile   string   `json:"commodity_file"`
	ContractFile    string   `json:"contract_file"`
	SessionFile     string   `json:"session_file"`
	HolidayFile     string   `json:"holiday_file"`
	FeesFile        string   `json:"fees_file"`
	StartTime       uint64   `json:"stime"`
	EndTime         uint64   `json:"etime"`
	Slippage        int32    `json:"slippage"`
	RatioSlippage   bool     `json:"ratio_slippage"`
	Mode            string   `json:"mode,omitempty"`
	UseExtParser    bool     `json:"use_ext_parser,omitempty"`
	UseExtExecuter  bool     `json:"use_ext_executer,omitempty"`
	MaxRunSeconds   int      `json:"max_run_seconds,omitempty"`
	RawTraderModule string     `json:"trader_module,omitempty"`
	LogConfigPath   string     `json:"log_config_path,omitempty"`
	ReplayTicks     []cta.Tick `json:"replay_ticks,omitempty"`
}

func cmdHFTBacktest(args []string) error {
	fs := flag.NewFlagSet("hft-backtest", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON HFT spec")
	outDir := fs.String("out", "", "output directory")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}
	absRuntime, _ := filepath.Abs(*runtimeDir)
	absOut, _ := filepath.Abs(*outDir)
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec hftRunSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.HotFile,
	); err != nil {
		return err
	}
	be, err := porter.NewNativeHFTBacktest()
	if err != nil {
		return err
	}
	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	stra := hftdemo.New(hftdemo.Config{
		Name: spec.StrategyName, Code: spec.Code, ExpSecs: spec.ExpSecs,
		Offset: spec.Offset, Freq: spec.Freq, PriceTick: spec.PriceTick, Lot: spec.Lot, SubL2: spec.SubL2,
	})
	res, runErr := host.RunHFTBacktest(be, host.HFTBacktestConfig{
		LibraryPath: defaultBtPorterLib(absRuntime), RuntimeDir: absRuntime, OutDir: absOut,
		StorageDir: spec.StorageDir, CommodityFile: spec.CommodityFile, ContractFile: spec.ContractFile,
		SessionFile: spec.SessionFile, HolidayFile: spec.HolidayFile, FeesFile: spec.FeesFile,
		HotFile: spec.HotFile, ReplayerMode: spec.ReplayerMode, StartTime: spec.StartTime, EndTime: spec.EndTime,
		CommodityRules: rules,
	}, stra)
	data, _ := json.MarshalIndent(res, "", "  ")
	_ = os.WriteFile(filepath.Join(absOut, "hft_summary.json"), data, 0o644)
	if runErr != nil {
		return runErr
	}
	fmt.Printf("PASS hft-backtest | strategy=%s | ticks=%d | orders=%d | trades=%d | ords_que=%d | ords_dtl=%d | trans=%d | out=%s\n",
		res.StrategyName, res.Stats.TickEvents, res.Stats.OrderEvents, res.Stats.TradeEvents,
		res.Stats.OrdQueEvents, res.Stats.OrdDtlEvents, res.Stats.TransEvents, res.StrategyOut)
	return nil
}

func cmdHFTOnline(args []string) error {
	fs := flag.NewFlagSet("hft-online", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON HFT spec")
	outDir := fs.String("out", "", "output directory")
	modeFlag := fs.String("mode", "", "override mode: readonly or sim")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}
	absRuntime, _ := filepath.Abs(*runtimeDir)
	absOut, _ := filepath.Abs(*outDir)
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec hftRunSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.HotFile,
	); err != nil {
		return err
	}
	if *modeFlag != "" {
		spec.Mode = *modeFlag
	}
	if spec.Mode == "" {
		spec.Mode = "readonly"
	}
	rt, err := porter.NewNativeOnlineBackend()
	if err != nil {
		return err
	}
	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	stra := hftdemo.New(hftdemo.Config{
		Name: spec.StrategyName, Code: spec.Code, ExpSecs: spec.ExpSecs,
		Offset: spec.Offset, Freq: spec.Freq, PriceTick: spec.PriceTick, Lot: spec.Lot, SubL2: spec.SubL2,
	})
	st, runErr := host.RunOnlineHFT(rt, host.HFTOnlineConfig{
		LibraryPath: defaultRtPorterLib(absRuntime), RuntimeDir: absRuntime, OutDir: absOut,
		StorageDir: spec.StorageDir, CommodityFile: spec.CommodityFile, ContractFile: spec.ContractFile,
		SessionFile: spec.SessionFile, HolidayFile: spec.HolidayFile, FeesFile: spec.FeesFile,
		SessionName: spec.SessionName, Mode: spec.Mode, TraderID: spec.TraderID, Slippage: spec.Slippage,
		UseExtParser: spec.UseExtParser, MaxRunSeconds: spec.MaxRunSeconds,
		RawTraderModule: spec.RawTraderModule, ReplayTicks: spec.ReplayTicks,
		CommodityRules: rules,
	}, stra)
	if runErr != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", runErr)
		host.ForceExit(1)
	}
	fmt.Printf("PASS hft-online | mode=%s | strategy=%s | init=%d | chnl_ready=%d\n",
		st.Mode, st.StrategyName, st.Stats.InitCalls, st.Stats.ChannelReadyEvents)
	host.ForceExit(0)
	return nil
}

func cmdSELBacktest(args []string) error {
	fs := flag.NewFlagSet("sel-backtest", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON SEL spec")
	outDir := fs.String("out", "", "output directory")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}
	absRuntime, _ := filepath.Abs(*runtimeDir)
	absOut, _ := filepath.Abs(*outDir)
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec selRunSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.LogConfigPath,
	); err != nil {
		return err
	}
	be, err := porter.NewNativeSELBacktest()
	if err != nil {
		return err
	}
	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	stra := seldemo.New(seldemo.Config{
		Name: spec.StrategyName, Codes: spec.Codes, Period: spec.Period, Window: spec.Window, Lot: spec.Lot,
	})
	res, runErr := host.RunSELBacktest(be, host.SELBacktestConfig{
		LibraryPath: defaultBtPorterLib(absRuntime), RuntimeDir: absRuntime, OutDir: absOut,
		StorageDir: spec.StorageDir, CommodityFile: spec.CommodityFile, ContractFile: spec.ContractFile,
		SessionFile: spec.SessionFile, HolidayFile: spec.HolidayFile, FeesFile: spec.FeesFile,
		StartTime: spec.StartTime, EndTime: spec.EndTime, Date: spec.Date, Time: spec.Time,
		Period: spec.SelPeriod, TrdTpl: spec.TrdTpl, Session: spec.Session,
		Slippage: spec.Slippage, RatioSlippage: spec.RatioSlippage,
		CommodityRules: rules,
	}, stra)
	data, _ := json.MarshalIndent(res, "", "  ")
	_ = os.WriteFile(filepath.Join(absOut, "sel_summary.json"), data, 0o644)
	if runErr != nil {
		return runErr
	}
	fmt.Printf("PASS sel-backtest | strategy=%s | calcs=%d | targets=%d | out=%s\n",
		res.StrategyName, res.Stats.CalcCalls, res.Stats.TargetSubmissions, res.StrategyOut)
	return nil
}

func cmdSELOnline(args []string) error {
	fs := flag.NewFlagSet("sel-online", flag.ContinueOnError)
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	configPath := fs.String("config", "", "path to JSON SEL spec")
	outDir := fs.String("out", "", "output directory")
	modeFlag := fs.String("mode", "", "override mode: readonly or sim")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *runtimeDir == "" || *configPath == "" || *outDir == "" {
		return fmt.Errorf("--runtime, --config and --out are required")
	}
	absRuntime, _ := filepath.Abs(*runtimeDir)
	absOut, _ := filepath.Abs(*outDir)
	raw, err := os.ReadFile(*configPath)
	if err != nil {
		return err
	}
	var spec selRunSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if err := resolveSpecPaths(
		&spec.StorageDir, &spec.CommodityFile, &spec.ContractFile,
		&spec.SessionFile, &spec.HolidayFile, &spec.FeesFile, &spec.LogConfigPath,
	); err != nil {
		return err
	}
	if *modeFlag != "" {
		spec.Mode = *modeFlag
	}
	if spec.Mode == "" {
		spec.Mode = "readonly"
	}
	rt, err := porter.NewNativeOnlineBackend()
	if err != nil {
		return err
	}
	rules, err := host.LoadCommodityRules(spec.CommodityFile)
	if err != nil {
		return err
	}
	stra := seldemo.New(seldemo.Config{
		Name: spec.StrategyName, Codes: spec.Codes, Period: spec.Period, Window: spec.Window, Lot: spec.Lot,
	})
	st, runErr := host.RunOnlineSEL(rt, host.SELOnlineConfig{
		LibraryPath: defaultRtPorterLib(absRuntime), RuntimeDir: absRuntime, OutDir: absOut,
		LogConfigPath: spec.LogConfigPath,
		StorageDir: spec.StorageDir, CommodityFile: spec.CommodityFile, ContractFile: spec.ContractFile,
		SessionFile: spec.SessionFile, HolidayFile: spec.HolidayFile, FeesFile: spec.FeesFile,
		SessionName: spec.Session, Mode: spec.Mode, Date: spec.Date, Time: spec.Time,
		Period: spec.SelPeriod, TrdTpl: spec.TrdTpl, Slippage: spec.Slippage,
		UseExtParser: spec.UseExtParser, UseExtExecuter: spec.UseExtExecuter,
		MaxRunSeconds: spec.MaxRunSeconds, RawTraderModule: spec.RawTraderModule,
		ReplayTicks: spec.ReplayTicks,
		CommodityRules: rules,
	}, stra)
	if runErr != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", runErr)
		host.ForceExit(1)
	}
	fmt.Printf("PASS sel-online | mode=%s | strategy=%s | init=%d | calc=%d | engine_init=%d\n", st.Mode, st.StrategyName, st.Stats.InitCalls, st.Stats.CalcCalls, st.Stats.EngineInitEvents)
	host.ForceExit(0)
	return nil
}

func cmdReport(args []string) error {
	fs := flag.NewFlagSet("report", flag.ContinueOnError)
	straDir := fs.String("strategy-dir", "", "strategy output dir containing funds/closes/trades/signals.csv")
	outDir := fs.String("out", "", "output directory for report.json and report.md")
	capital := fs.Float64("capital", 100000.0, "initial capital")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *straDir == "" {
		return fmt.Errorf("--strategy-dir is required")
	}
	if *outDir == "" {
		*outDir = *straDir
	}
	m, err := report.Analyze(*straDir, *capital)
	if err != nil {
		return err
	}
	jp, mp, err := report.WriteReport(m, *outDir)
	if err != nil {
		return err
	}
	fmt.Printf("PASS report | days=%d | trades=%d | return=%.2f (%.2f%%) | maxdd=%.2f%% | sharpe=%.3f | json=%s | md=%s\n",
		m.TradingDays, m.TotalTrades, m.TotalReturn, m.TotalReturnPct, m.MaxDrawdownPct, m.Sharpe, jp, mp)
	return nil
}

func cmdData(args []string) error {
	if len(args) < 1 {
		return fmt.Errorf("usage: wtgo data <read-bars|read-ticks|read-dmb-bars|read-dmb-ticks|read-ordque|read-orddtl|read-trans|dump-bars|dump-ticks|trans-csv|resample> [flags]")
	}
	action := args[0]
	fs := flag.NewFlagSet("data "+action, flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	file := fs.String("file", "", "DSB file path")
	binDir := fs.String("bin-dir", "", "DSB folder")
	csvDir := fs.String("csv-dir", "", "CSV folder")
	period := fs.String("period", "m1", "period (m1/m5/d)")
	filter := fs.String("filter", "", "filename filter")
	fromTime := fs.Uint64("from", 0, "resample start time")
	endTime := fs.Uint64("end", 0, "resample end time")
	times := fs.Uint("times", 5, "resample multiplier")
	sess := fs.String("session", "SD0930", "session info")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	if *rt == "" {
		return fmt.Errorf("--runtime is required")
	}
	absRT, _ := filepath.Abs(*rt)
	switch action {
	case "read-bars":
		bars, err := tools.DtHelperReadDSBBars(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-bars | count=%d\n", len(bars))
	case "read-ticks":
		ticks, err := tools.DtHelperReadDSBTicks(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-ticks | count=%d\n", len(ticks))
	case "read-dmb-bars":
		bars, err := tools.DtHelperReadDMBBars(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-dmb-bars | count=%d\n", len(bars))
	case "read-dmb-ticks":
		ticks, err := tools.DtHelperReadDMBTicks(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-dmb-ticks | count=%d\n", len(ticks))
	case "read-ordque":
		items, err := tools.DtHelperReadDSBOrdQue(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-ordque | count=%d\n", len(items))
	case "read-orddtl":
		items, err := tools.DtHelperReadDSBOrdDtl(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-orddtl | count=%d\n", len(items))
	case "read-trans":
		items, err := tools.DtHelperReadDSBTrans(absRT, *file)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data read-trans | count=%d\n", len(items))
	case "dump-bars":
		if err := tools.DtHelperDumpBars(absRT, *binDir, *csvDir, *filter); err != nil {
			return err
		}
		fmt.Printf("PASS data dump-bars | bin=%s | csv=%s\n", *binDir, *csvDir)
	case "dump-ticks":
		if err := tools.DtHelperDumpTicks(absRT, *binDir, *csvDir, *filter); err != nil {
			return err
		}
		fmt.Printf("PASS data dump-ticks | bin=%s | csv=%s\n", *binDir, *csvDir)
	case "trans-csv":
		if err := tools.DtHelperTransCSVBars(absRT, *csvDir, *binDir, *period); err != nil {
			return err
		}
		fmt.Printf("PASS data trans-csv | csv=%s | bin=%s | period=%s\n", *csvDir, *binDir, *period)
	case "resample":
		bars, err := tools.DtHelperResampleBars(absRT, *file, *fromTime, *endTime, *period, uint32(*times), *sess)
		if err != nil {
			return err
		}
		fmt.Printf("PASS data resample | count=%d\n", len(bars))
	default:
		return fmt.Errorf("unknown data action %q", action)
	}
	return nil
}

func cmdMQ(args []string) error {
	fs := flag.NewFlagSet("mq", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	url := fs.String("url", "ipc:///tmp/wt_go_mq_test.ipc", "nanomsg URL")
	topic := fs.String("topic", "TEST", "topic")
	payload := fs.String("payload", "hello_wt_go", "message payload")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" {
		return fmt.Errorf("--runtime is required")
	}
	absRT, _ := filepath.Abs(*rt)
	msgs, err := tools.MsgQueRoundTrip(absRT, *url, *topic, *payload)
	if err != nil {
		return err
	}
	b, _ := json.MarshalIndent(msgs, "", "  ")
	fmt.Println(string(b))
	if len(msgs) == 0 {
		return fmt.Errorf("mq roundtrip received 0 messages")
	}
	return nil
}

func cmdServo(args []string) error {
	fs := flag.NewFlagSet("servo", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	cfg := fs.String("config", "", "dtservo config file (optional for version check)")
	logCfg := fs.String("log", "", "log config file")
	code := fs.String("code", "", "stdCode")
	kind := fs.String("kind", "bars", "bars or ticks")
	mode := fs.String("mode", "count", "count, range, or date")
	period := fs.String("period", "d1", "period")
	count := fs.Uint("count", 10, "count")
	beginTime := fs.Uint64("begin", 0, "begin time")
	endTime := fs.Uint64("end", 0, "end time")
	uDate := fs.Uint("date", 0, "trading date YYYYMMDD")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" {
		return fmt.Errorf("--runtime is required")
	}
	absRT, _ := filepath.Abs(*rt)
	ver, err := tools.DtServoVersion(absRT)
	if err != nil {
		return err
	}
	if *cfg == "" || *code == "" {
		fmt.Printf("PASS servo version | version=%q\n", ver)
		return nil
	}
	if *kind == "ticks" {
		var ticks []cta.Tick
		switch *mode {
		case "range":
			ticks, err = tools.DtServoGetTicksByRange(absRT, *cfg, *logCfg, *code, *beginTime, *endTime)
		case "date":
			ticks, err = tools.DtServoGetTicksByDate(absRT, *cfg, *logCfg, *code, uint32(*uDate))
		default:
			ticks, err = tools.DtServoGetTicksByCount(absRT, *cfg, *logCfg, *code, uint32(*count), *endTime)
		}
		if err != nil {
			return err
		}
		_ = tools.DtServoClearCache(absRT)
		fmt.Printf("PASS servo query | version=%q | kind=ticks | mode=%s | code=%s | ticks=%d\n", ver, *mode, *code, len(ticks))
		return nil
	}
	var bars []cta.Bar
	switch *mode {
	case "range":
		bars, err = tools.DtServoGetBarsByRange(absRT, *cfg, *logCfg, *code, *period, *beginTime, *endTime)
	case "date":
		bars, err = tools.DtServoGetBarsByDate(absRT, *cfg, *logCfg, *code, *period, uint32(*uDate))
	default:
		bars, err = tools.DtServoGetBarsByCount(absRT, *cfg, *logCfg, *code, *period, uint32(*count), *endTime)
	}
	if err != nil {
		return err
	}
	_ = tools.DtServoClearCache(absRT)
	fmt.Printf("PASS servo query | version=%q | kind=bars | mode=%s | code=%s | period=%s | bars=%d\n", ver, *mode, *code, *period, len(bars))
	return nil
}

func cmdExec(args []string) error {
	fs := flag.NewFlagSet("exec", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	cfg := fs.String("config", "", "exec config file (optional for version check)")
	logCfg := fs.String("log", "logcfgexec.yaml", "exec log config file")
	posJSON := fs.String("positions", "", "JSON map of stdCode -> targetQty")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" {
		return fmt.Errorf("--runtime is required")
	}
	absRT, _ := filepath.Abs(*rt)
	if *cfg == "" {
		dpVer, err := tools.DtPorterVersion(absRT)
		if err != nil {
			return err
		}
		exVer, err := tools.ExecMonVersion(absRT)
		if err != nil {
			return err
		}
		fmt.Printf("PASS exec/dtporter | dtporter=%q | execmon=%q\n", dpVer, exVer)
		return nil
	}
	if err := rejectLiveBrokerConfig(*cfg); err != nil {
		return err
	}
	pos := map[string]float64{}
	if *posJSON != "" {
		if err := json.Unmarshal([]byte(*posJSON), &pos); err != nil {
			return err
		}
	}
	res, err := tools.ExecMonRun(absRT, *logCfg, *cfg, pos)
	if err != nil {
		return err
	}
	b, _ := json.MarshalIndent(res, "", "  ")
	fmt.Println(string(b))
	host.ForceExit(0)
	return nil
}
