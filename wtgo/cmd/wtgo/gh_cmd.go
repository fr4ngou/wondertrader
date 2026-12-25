package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strings"

	"wondertrader/wtgo/internal/ghhost"
	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/registry"
)

func cmdListStrategies(args []string) error {
	fs := flag.NewFlagSet("list-strategies", flag.ContinueOnError)
	asJSON := fs.Bool("json", false, "output strategies as JSON")
	if err := fs.Parse(args); err != nil {
		return err
	}
	entries := registry.List()
	if *asJSON {
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(entries)
	}
	for _, e := range entries {
		fmt.Printf("%-4s %-16s %s\n", e.Engine, e.Name, e.Description)
	}
	return nil
}

func cmdGHBacktest(args []string) error {
	fs := flag.NewFlagSet("gh-backtest", flag.ContinueOnError)
	specPath := fs.String("spec", "", "path to GHBacktestSpec JSON file")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if strings.TrimSpace(*specPath) == "" {
		return fmt.Errorf("--spec is required")
	}
	raw, err := os.ReadFile(*specPath)
	if err != nil {
		return err
	}
	var spec ghhost.GHBacktestSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if strings.TrimSpace(spec.LibraryPath) == "" && strings.TrimSpace(spec.RuntimeDir) != "" {
		spec.LibraryPath = defaultBtPorterLib(spec.RuntimeDir)
	}
	eng := strings.ToLower(strings.TrimSpace(spec.Member.Engine))
	if eng == "" && registry.Has("hft", spec.Member.Entrypoint) && !registry.Has("cta", spec.Member.Entrypoint) {
		eng = "hft"
	}
	var (
		btBe  porter.BacktestBackend
		hftBe porter.HFTBacktestBackend
	)
	if eng == "hft" {
		hftBe, err = porter.NewNativeHFTBacktest()
		if err != nil {
			return err
		}
	} else {
		btBe, err = porter.NewNativeBackend()
		if err != nil {
			return err
		}
	}
	if err := ghhost.RunManagedBacktest(btBe, hftBe, spec); err != nil {
		return err
	}
	fmt.Printf("PASS gh-backtest | strategy=%s | out=%s\n", spec.Member.InstanceName, spec.OutDir)
	return nil
}

func cmdGHOnline(args []string) error {
	fs := flag.NewFlagSet("gh-online", flag.ContinueOnError)
	specPath := fs.String("spec", "", "path to GHOnlineSpec JSON file")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if strings.TrimSpace(*specPath) == "" {
		return fmt.Errorf("--spec is required")
	}
	raw, err := os.ReadFile(*specPath)
	if err != nil {
		return err
	}
	var spec ghhost.GHOnlineSpec
	if err := json.Unmarshal(raw, &spec); err != nil {
		return err
	}
	if strings.TrimSpace(spec.LibraryPath) == "" && strings.TrimSpace(spec.RuntimeDir) != "" {
		spec.LibraryPath = defaultRtPorterLib(spec.RuntimeDir)
	}
	if strings.TrimSpace(spec.IPCToken) == "" {
		spec.IPCToken = strings.TrimSpace(os.Getenv("GUANHENG_WTGO_IPC_TOKEN"))
	}
	spec.SkipReleaseOnExit = true
	rt, err := porter.NewNativeOnlineBackend()
	if err != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", err)
		host.ForceExit(1)
	}
	if runErr := ghhost.RunManagedOnline(rt, spec); runErr != nil {
		fmt.Fprintf(os.Stderr, "ERROR: %v\n", runErr)
		host.ForceExit(1)
	}
	host.ForceExit(0)
	return nil
}
