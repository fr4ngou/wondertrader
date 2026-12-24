package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	"wondertrader/wtgo/internal/datahelper"
	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/hotpicker"
	"wondertrader/wtgo/internal/optimizer"
	"wondertrader/wtgo/internal/tools"
	"wondertrader/wtgo/pkg/cta"
)

func rejectLiveBrokerConfig(cfgPath string) error {
	return host.ValidateTraderConfigFile(cfgPath)
}

func cmdDtPorter(args []string) error {
	fs := flag.NewFlagSet("dt-porter", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	cfg := fs.String("config", "", "dtporter config file")
	logCfg := fs.String("log", "", "dtporter log config file")
	parserID := fs.String("parser-id", "ext_parser_dt", "ExtParser id")
	dumperID := fs.String("dumper-id", "ext_dumper_dt", "ExtDumper id")
	ticksFile := fs.String("ticks", "", "optional JSON array of ticks to push")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" || *cfg == "" || *logCfg == "" {
		return fmt.Errorf("--runtime, --config and --log are required")
	}
	absRT, _ := filepath.Abs(*rt)
	var ticks []cta.Tick
	if *ticksFile != "" {
		raw, err := os.ReadFile(*ticksFile)
		if err != nil {
			return err
		}
		if err := json.Unmarshal(raw, &ticks); err != nil {
			return err
		}
	}
	res, err := tools.DtPorterRunSmoke(absRT, *cfg, *logCfg, *parserID, *dumperID, ticks)
	if err != nil {
		return err
	}
	b, _ := json.MarshalIndent(res, "", "  ")
	fmt.Println(string(b))
	host.ForceExit(0)
	return nil
}

func cmdTraderDump(args []string) error {
	fs := flag.NewFlagSet("trader-dump", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	cfg := fs.String("config", "", "trader dumper config JSON (local sim only)")
	logCfg := fs.String("log", "", "log config file")
	waitMs := fs.Int("wait-ms", 500, "wait milliseconds for sim callbacks")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" || *cfg == "" || *logCfg == "" {
		return fmt.Errorf("--runtime, --config and --log are required")
	}
	if err := rejectLiveBrokerConfig(*cfg); err != nil {
		return err
	}
	absRT, _ := filepath.Abs(*rt)
	res, err := tools.TraderDumperRun(absRT, *logCfg, *cfg, *waitMs)
	if err != nil {
		return err
	}
	b, _ := json.MarshalIndent(res, "", "  ")
	fmt.Println(string(b))
	host.ForceExit(0)
	return nil
}

func cmdOptimize(args []string) error {
	fs := flag.NewFlagSet("optimize", flag.ContinueOnError)
	mode := fs.String("mode", "grid", "grid or ga")
	cfg := fs.String("config", "", "optimizer JSON spec")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *cfg == "" {
		return fmt.Errorf("--config is required")
	}
	raw, err := os.ReadFile(*cfg)
	if err != nil {
		return err
	}
	switch *mode {
	case "grid":
		var spec optimizer.GridSpec
		if err := json.Unmarshal(raw, &spec); err != nil {
			return err
		}
		res, err := optimizer.RunGrid(spec, nil)
		if err != nil {
			return err
		}
		if len(res) == 0 {
			return fmt.Errorf("optimizer produced 0 candidates")
		}
		fmt.Printf("PASS optimize grid | count=%d | best_score=%.6f | best_params=%v | out=%s\n",
			len(res), res[0].Score, res[0].Params, spec.OutDir)
	case "ga":
		var spec optimizer.GASpec
		if err := json.Unmarshal(raw, &spec); err != nil {
			return err
		}
		res, err := optimizer.RunGA(spec, nil)
		if err != nil {
			return err
		}
		if len(res) == 0 {
			return fmt.Errorf("GA optimizer produced 0 candidates")
		}
		fmt.Printf("PASS optimize ga | count=%d | best_score=%.6f | best_params=%v | out=%s\n",
			len(res), res[0].Score, res[0].Params, spec.OutDir)
	default:
		return fmt.Errorf("unknown optimize mode %q (expected grid or ga)", *mode)
	}
	return nil
}

func cmdHotPick(args []string) error {
	fs := flag.NewFlagSet("hotpick", flag.ContinueOnError)
	input := fs.String("input", "", "daily contract stats JSON file")
	outDir := fs.String("out", "", "output directory for hots.json and seconds.json")
	confirm := fs.Int("confirm-days", 1, "consecutive days before dominant switch")
	useHold := fs.Bool("use-hold", true, "rank by volume+open_interest")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *input == "" || *outDir == "" {
		return fmt.Errorf("--input and --out are required")
	}
	stats, err := hotpicker.LoadStatsJSON(*input)
	if err != nil {
		return err
	}
	hots, secs := hotpicker.Pick(stats, hotpicker.Config{ConfirmDays: *confirm, UseHold: *useHold})
	hp, sp, err := hotpicker.WriteHotFiles(*outDir, hots, secs)
	if err != nil {
		return err
	}
	fmt.Printf("PASS hotpick | hots=%s | seconds=%s\n", hp, sp)
	return nil
}

func cmdFetch(args []string) error {
	fs := flag.NewFlagSet("fetch", flag.ContinueOnError)
	rt := fs.String("runtime", "", "WT native runtime dir")
	provider := fs.String("provider", "mock", "csv or mock")
	input := fs.String("input", "", "CSV input path (for provider=csv)")
	code := fs.String("code", "SSE.ETF.510300", "stdCode")
	period := fs.String("period", "d1", "period")
	count := fs.Int("count", 30, "bar count")
	out := fs.String("out", "", "output DSB file path")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rt == "" || *out == "" {
		return fmt.Errorf("--runtime and --out are required")
	}
	absRT, _ := filepath.Abs(*rt)
	var p datahelper.Provider
	switch *provider {
	case "csv":
		if *input == "" {
			return fmt.Errorf("--input is required for provider=csv")
		}
		p = datahelper.CSVProvider{Path: *input}
	case "mock":
		p = datahelper.MockProvider{StartDate: 20240102, BasePrice: 3.5}
	default:
		return fmt.Errorf("unknown provider %q (supported offline: csv, mock)", *provider)
	}
	n, err := datahelper.ExportBarsToDSB(absRT, p, *code, *period, *count, *out)
	if err != nil {
		return err
	}
	fmt.Printf("PASS fetch | provider=%s | code=%s | bars=%d | out=%s\n", p.Name(), *code, n, *out)
	return nil
}
