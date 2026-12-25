package screener

import "fmt"

func init() {
	MustRegister(&highTightFlagScreener{})
}

// highTightFlagScreener selects symbols showing strong momentum followed by tight,
// high-level consolidation and shrinking volume.
type highTightFlagScreener struct{}

func (p *highTightFlagScreener) Name() string { return "high_tight_flag" }
func (p *highTightFlagScreener) Description() string {
	return "High tight flag: strong momentum, tight high-level consolidation, and volume contraction"
}

type highTightFlagCfg struct {
	momentumWindow        int
	consolidationWindow   int
	volWindow             int
	minMomentumRatio      float64
	maxConsolidationRatio float64
	minHighLevelRatio     float64
	maxVolRatio           float64
}

func highTightFlagParams(opts Options) highTightFlagCfg {
	cfg := highTightFlagCfg{
		momentumWindow:        ParamInt(opts.Params, "momentum_window", 40),
		consolidationWindow:   ParamInt(opts.Params, "consolidation_window", 10),
		volWindow:             ParamInt(opts.Params, "vol_window", 20),
		minMomentumRatio:      ParamFloat(opts.Params, "min_momentum_ratio", 1.6),
		maxConsolidationRatio: ParamFloat(opts.Params, "max_consolidation_ratio", 1.15),
		minHighLevelRatio:     ParamFloat(opts.Params, "min_high_level_ratio", 0.8),
		maxVolRatio:           ParamFloat(opts.Params, "max_vol_ratio", 0.6),
	}
	if cfg.momentumWindow < 2 {
		cfg.momentumWindow = 2
	}
	if cfg.consolidationWindow < 2 {
		cfg.consolidationWindow = 2
	}
	if cfg.volWindow < 1 {
		cfg.volWindow = 1
	}
	if cfg.minMomentumRatio < 0 {
		cfg.minMomentumRatio = 0
	}
	if cfg.maxConsolidationRatio < 0 {
		cfg.maxConsolidationRatio = 0
	}
	if cfg.minHighLevelRatio < 0 {
		cfg.minHighLevelRatio = 0
	}
	if cfg.maxVolRatio < 0 {
		cfg.maxVolRatio = 0
	}
	return cfg
}

func (p *highTightFlagScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	cfg := highTightFlagParams(opts)
	need := cfg.momentumWindow
	if cfg.consolidationWindow > need {
		need = cfg.consolidationWindow
	}
	if cfg.volWindow+1 > need {
		need = cfg.volWindow + 1
	}
	minBars := uint32(need)
	var picks []Pick

	for _, code := range uniqueUniverse(universe) {
		bars, err := FetchBars(ctx, code, minBars, opts)
		if err != nil || len(bars) < int(minBars) {
			continue
		}
		n := len(bars)
		last := bars[n-1]

		highM := bars[n-cfg.momentumWindow].High
		lowM := bars[n-cfg.momentumWindow].Low
		for i := n - cfg.momentumWindow + 1; i < n; i++ {
			if bars[i].High > highM {
				highM = bars[i].High
			}
			if bars[i].Low < lowM {
				lowM = bars[i].Low
			}
		}

		highC := bars[n-cfg.consolidationWindow].High
		lowC := bars[n-cfg.consolidationWindow].Low
		for i := n - cfg.consolidationWindow + 1; i < n; i++ {
			if bars[i].High > highC {
				highC = bars[i].High
			}
			if bars[i].Low < lowC {
				lowC = bars[i].Low
			}
		}

		var volSum float64
		for i := n - 1 - cfg.volWindow; i < n-1; i++ {
			volSum += bars[i].Volume
		}
		volMA := volSum / float64(cfg.volWindow)

		if lowM <= 0 || lowC <= 0 || highM <= 0 || volMA <= 0 {
			continue
		}

		momentumRatio := highM / lowM
		consolidationRatio := highC / lowC
		highLevelRatio := lowC / highM
		volRatio := last.Volume / volMA

		if !isFinite(momentumRatio) || !isFinite(consolidationRatio) || !isFinite(highLevelRatio) || !isFinite(volRatio) {
			continue
		}

		if momentumRatio <= cfg.minMomentumRatio {
			continue
		}
		if consolidationRatio >= cfg.maxConsolidationRatio {
			continue
		}
		if lowC < highM*cfg.minHighLevelRatio {
			continue
		}
		if last.Volume >= volMA*cfg.maxVolRatio {
			continue
		}

		picks = append(picks, Pick{
			Code:   code,
			Score:  momentumRatio,
			Reason: fmt.Sprintf("momentum %.2fx > %.2fx, consolidation %.2fx < %.2fx, vol %.2fx < %.2fx", momentumRatio, cfg.minMomentumRatio, consolidationRatio, cfg.maxConsolidationRatio, volRatio, cfg.maxVolRatio),
			Meta: map[string]any{
				"momentum_ratio":      momentumRatio,
				"consolidation_ratio": consolidationRatio,
				"high_level_ratio":    highLevelRatio,
				"vol_ratio":           volRatio,
				"high_m":              highM,
				"low_m":               lowM,
				"high_c":              highC,
				"low_c":               lowC,
				"vol_ma":              volMA,
				"volume":              last.Volume,
				"close":               last.Close,
			},
		})
	}
	return picks, nil
}
