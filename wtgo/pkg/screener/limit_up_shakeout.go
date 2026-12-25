package screener

import "fmt"

func init() {
	MustRegister(&limitUpShakeoutScreener{})
}

// limitUpShakeoutScreener selects symbols that hit limit-up yesterday, then pull back on a
// high-volume bearish bar today while holding above yesterday's close.
type limitUpShakeoutScreener struct{}

func (p *limitUpShakeoutScreener) Name() string { return "limit_up_shakeout" }
func (p *limitUpShakeoutScreener) Description() string {
	return "Limit-up yesterday followed by high-volume bearish bar holding yesterday's close"
}

func limitUpShakeoutParams(opts Options) (limitUpRatio, volMult float64) {
	limitUpRatio = ParamFloat(opts.Params, "limit_up_ratio", 1.095)
	if limitUpRatio < 1.0 {
		limitUpRatio = 1.0
	}
	volMult = ParamFloat(opts.Params, "vol_mult", 2.0)
	if volMult < 0 {
		volMult = 0
	}
	return limitUpRatio, volMult
}

func (p *limitUpShakeoutScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	limitUpRatio, volMult := limitUpShakeoutParams(opts)
	const minBars uint32 = 3
	var picks []Pick

	for _, code := range uniqueUniverse(universe) {
		bars, err := FetchBars(ctx, code, minBars, opts)
		if err != nil || len(bars) < int(minBars) {
			continue
		}
		n := len(bars)
		prev2 := bars[n-3]
		prev1 := bars[n-2]
		today := bars[n-1]

		if prev2.Close <= 0 || prev1.Close <= 0 || prev1.Volume <= 0 {
			continue
		}

		prev1GainRatio := prev1.Close / prev2.Close
		volRatio := today.Volume / prev1.Volume
		if !isFinite(prev1GainRatio) || !isFinite(volRatio) {
			continue
		}

		if prev1.Close < prev2.Close*limitUpRatio {
			continue
		}
		if today.Close >= today.Open {
			continue
		}
		if today.Volume <= prev1.Volume*volMult {
			continue
		}
		if today.Low < prev1.Close {
			continue
		}

		picks = append(picks, Pick{
			Code:   code,
			Score:  volRatio,
			Reason: fmt.Sprintf("prev gain %.2f%%, vol %.2fx > %.2fx, low %.4f >= prev close %.4f", (prev1GainRatio-1)*100, volRatio, volMult, today.Low, prev1.Close),
			Meta: map[string]any{
				"prev2_close":      prev2.Close,
				"prev1_close":      prev1.Close,
				"prev1_gain_ratio": prev1GainRatio,
				"open":             today.Open,
				"close":            today.Close,
				"low":              today.Low,
				"volume":           today.Volume,
				"prev1_volume":     prev1.Volume,
				"vol_ratio":        volRatio,
			},
		})
	}
	return picks, nil
}
