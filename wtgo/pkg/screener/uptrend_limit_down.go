package screener

import "fmt"

func init() {
	MustRegister(&uptrendLimitDownScreener{})
}

// uptrendLimitDownScreener selects symbols in an uptrend (yesterday's short MA > long MA)
// that experience a high-volume limit-down bar today.
type uptrendLimitDownScreener struct{}

func (p *uptrendLimitDownScreener) Name() string { return "uptrend_limit_down" }
func (p *uptrendLimitDownScreener) Description() string {
	return "High-volume limit-down bar while prior-day short MA remains above long MA"
}

type uptrendLimitDownCfg struct {
	shortMA        int
	longMA         int
	volWindow      int
	limitDownRatio float64
	volMult        float64
}

func uptrendLimitDownParams(opts Options) uptrendLimitDownCfg {
	cfg := uptrendLimitDownCfg{
		shortMA:        ParamInt(opts.Params, "short_ma", 20),
		longMA:         ParamInt(opts.Params, "long_ma", 60),
		volWindow:      ParamInt(opts.Params, "vol_window", 20),
		limitDownRatio: ParamFloat(opts.Params, "limit_down_ratio", 0.905),
		volMult:        ParamFloat(opts.Params, "vol_mult", 2.0),
	}
	if cfg.shortMA < 2 {
		cfg.shortMA = 2
	}
	if cfg.longMA < 2 {
		cfg.longMA = 2
	}
	if cfg.volWindow < 1 {
		cfg.volWindow = 1
	}
	if cfg.volMult < 0 {
		cfg.volMult = 0
	}
	return cfg
}

func (p *uptrendLimitDownScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	cfg := uptrendLimitDownParams(opts)
	need := cfg.shortMA + 1
	if cfg.longMA+1 > need {
		need = cfg.longMA + 1
	}
	if cfg.volWindow > need {
		need = cfg.volWindow
	}
	minBars := uint32(need)
	var picks []Pick

	for _, code := range uniqueUniverse(universe) {
		bars, err := FetchBars(ctx, code, minBars, opts)
		if err != nil || len(bars) < int(minBars) {
			continue
		}
		n := len(bars)
		prev := bars[n-2]
		today := bars[n-1]

		var shortSum float64
		for i := n - 1 - cfg.shortMA; i < n-1; i++ {
			shortSum += bars[i].Close
		}
		prevMAShort := shortSum / float64(cfg.shortMA)

		var longSum float64
		for i := n - 1 - cfg.longMA; i < n-1; i++ {
			longSum += bars[i].Close
		}
		prevMALong := longSum / float64(cfg.longMA)

		var volSum float64
		for i := n - cfg.volWindow; i < n; i++ {
			volSum += bars[i].Volume
		}
		todayVolMA := volSum / float64(cfg.volWindow)

		if prev.Close <= 0 || todayVolMA <= 0 {
			continue
		}
		dropRatio := today.Close / prev.Close
		volRatio := today.Volume / todayVolMA
		if !isFinite(prevMAShort) || !isFinite(prevMALong) || !isFinite(todayVolMA) || !isFinite(dropRatio) || !isFinite(volRatio) {
			continue
		}

		if prevMAShort <= prevMALong {
			continue
		}
		if today.Close > prev.Close*cfg.limitDownRatio {
			continue
		}
		if today.Volume <= todayVolMA*cfg.volMult {
			continue
		}

		picks = append(picks, Pick{
			Code:   code,
			Score:  volRatio,
			Reason: fmt.Sprintf("prev ma%d %.4f > ma%d %.4f, drop %.2f%%, vol %.2fx > %.2fx", cfg.shortMA, prevMAShort, cfg.longMA, prevMALong, (dropRatio-1)*100, volRatio, cfg.volMult),
			Meta: map[string]any{
				"prev_ma_short": prevMAShort,
				"prev_ma_long":  prevMALong,
				"prev_close":    prev.Close,
				"close":         today.Close,
				"drop_ratio":    dropRatio,
				"volume":        today.Volume,
				"vol_ma":        todayVolMA,
				"vol_ratio":     volRatio,
			},
		})
	}
	return picks, nil
}
