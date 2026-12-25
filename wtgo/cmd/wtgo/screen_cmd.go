package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"wondertrader/wtgo/pkg/screener"
	"wondertrader/wtgo/pkg/wtdtservo"
)

func splitCSV(s string) []string {
	if strings.TrimSpace(s) == "" {
		return nil
	}
	parts := strings.Split(s, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if trimmed := strings.TrimSpace(p); trimmed != "" {
			out = append(out, trimmed)
		}
	}
	return out
}

func cmdScreen(args []string) error {
	fs := flag.NewFlagSet("screen", flag.ContinueOnError)
	list := fs.Bool("list", false, "list registered screeners")
	screenersArg := fs.String("screeners", "", "comma-separated screener names (pipeline)")
	runtimeDir := fs.String("runtime", "", "path to WT native runtime directory")
	cfgFile := fs.String("config", "", "path to dtservo config file")
	logCfg := fs.String("log", "", "path to dtservo log config file")
	codesArg := fs.String("codes", "", "comma-separated stdCodes")
	contractsPath := fs.String("contracts", "", "path to WT contracts.json")
	tradeDate := fs.Uint("date", 0, "trading date YYYYMMDD")
	endTime := fs.Uint64("end-time", 0, "query end time YYYYMMDDHHMM")
	period := fs.String("period", "d1", "bar period (e.g. d1, m5)")
	adjust := fs.String("adjust", "hfq", "adjustment mode: hfq, qfq, or none")
	topN := fs.Int("top", 0, "limit output to top N picks (0 = unlimited)")
	excludeToday := fs.Bool("exclude-today", false, "exclude bars matching --date")
	paramsJSON := fs.String("params", "{}", "JSON object of screener parameters")
	asJSON := fs.Bool("json", false, "output as JSON")
	if err := fs.Parse(args); err != nil {
		return err
	}

	if *list {
		infos := screener.List()
		if *asJSON {
			enc := json.NewEncoder(os.Stdout)
			enc.SetIndent("", "  ")
			return enc.Encode(infos)
		}
		for _, info := range infos {
			fmt.Printf("%-16s %s\n", info.Name, info.Description)
		}
		return nil
	}

	screenerNames := splitCSV(*screenersArg)
	if len(screenerNames) == 0 {
		return fmt.Errorf("--screeners is required (or use --list)")
	}
	if strings.TrimSpace(*runtimeDir) == "" || strings.TrimSpace(*cfgFile) == "" {
		return fmt.Errorf("--runtime and --config are required")
	}

	seen := make(map[string]struct{})
	var universe []string
	addCode := func(c string) {
		if _, ok := seen[c]; ok {
			return
		}
		seen[c] = struct{}{}
		universe = append(universe, c)
	}
	for _, c := range splitCSV(*codesArg) {
		addCode(c)
	}
	if strings.TrimSpace(*contractsPath) != "" {
		fromFile, err := wtdtservo.LoadUniverseFromContracts(*contractsPath)
		if err != nil {
			return err
		}
		for _, c := range fromFile {
			addCode(c)
		}
	}
	if len(universe) == 0 {
		return fmt.Errorf("--codes or --contracts must supply at least one symbol")
	}

	params := make(map[string]any)
	rawParams := strings.TrimSpace(*paramsJSON)
	if rawParams != "" {
		dec := json.NewDecoder(strings.NewReader(rawParams))
		dec.UseNumber()
		if err := dec.Decode(&params); err != nil {
			return fmt.Errorf("invalid --params JSON: %w", err)
		}
		if params == nil {
			params = make(map[string]any)
		}
	}

	absRT, err := filepath.Abs(*runtimeDir)
	if err != nil {
		return err
	}
	absCfg, err := filepath.Abs(*cfgFile)
	if err != nil {
		return err
	}
	servoCtx := wtdtservo.New(absRT, absCfg, *logCfg, uint32(*tradeDate), *endTime)
	defer func() {
		_ = servoCtx.ClearCache()
	}()

	opts := screener.Options{
		Period:            *period,
		Adjust:            *adjust,
		TopN:              *topN,
		ExcludeCurrentDay: *excludeToday,
		Params:            params,
	}

	var picks []screener.Pick
	if len(screenerNames) == 1 {
		picks, err = screener.Run(screenerNames[0], servoCtx, universe, opts)
	} else {
		picks, err = screener.RunPipeline(screenerNames, servoCtx, universe, opts)
	}
	if err != nil {
		return err
	}
	if picks == nil {
		picks = []screener.Pick{}
	}

	if *asJSON {
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(picks)
	}
	fmt.Printf("PASS screen | screeners=%s | universe=%d | picks=%d\n",
		strings.Join(screenerNames, ","), len(universe), len(picks))
	for _, pk := range picks {
		fmt.Printf("%-20s score=%.4f  %s\n", pk.Code, pk.Score, pk.Reason)
	}
	return nil
}
