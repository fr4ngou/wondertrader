package screener

import (
	"fmt"
	"sort"
)

func init() {
	MustRegister(&rpsBreakoutScreener{})
}

// rpsBreakoutScreener ranks symbols cross-sectionally by N-bar return percentile (0..100, average rank
// for ties matching pandas.Series.rank(pct=True)*100) and requires price near the period high.
type rpsBreakoutScreener struct{}

func (p *rpsBreakoutScreener) Name() string { return "rps_breakout" }
func (p *rpsBreakoutScreener) Description() string {
	return "Relative Price Strength cross-sectional percentile rank near period high"
}

func rpsBreakoutParams(opts Options) (period int, threshold, nearHighRatio float64) {
	period = ParamInt(opts.Params, "period", 120)
	if period < 2 {
		period = 2
	}
	threshold = ParamFloat(opts.Params, "threshold", 90.0)
	if threshold < 0 {
		threshold = 0
	} else if threshold > 100 {
		threshold = 100
	}
	nearHighRatio = ParamFloat(opts.Params, "near_high_ratio", 0.90)
	if nearHighRatio < 0 {
		nearHighRatio = 0
	} else if nearHighRatio > 1 {
		nearHighRatio = 1
	}
	return period, threshold, nearHighRatio
}

func (p *rpsBreakoutScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	period, threshold, nearHighRatio := rpsBreakoutParams(opts)
	minBars := uint32(period + 1)

	type candidate struct {
		code    string
		pct     float64
		close   float64
		maxHigh float64
	}
	var cands []candidate

	for _, code := range uniqueUniverse(universe) {
		bars, err := FetchBars(ctx, code, minBars, opts)
		if err != nil || len(bars) < int(minBars) {
			continue
		}
		n := len(bars)
		last := bars[n-1]
		base := bars[n-1-period].Close
		if base <= 0 {
			continue
		}
		pct := (last.Close - base) / base
		if !isFinite(pct) {
			continue
		}
		maxHigh := bars[n-period].High
		for i := n - period + 1; i < n; i++ {
			if bars[i].High > maxHigh {
				maxHigh = bars[i].High
			}
		}
		cands = append(cands, candidate{
			code:    code,
			pct:     pct,
			close:   last.Close,
			maxHigh: maxHigh,
		})
	}
	if len(cands) == 0 {
		return nil, nil
	}

	order := make([]int, len(cands))
	for i := range order {
		order[i] = i
	}
	sort.Slice(order, func(i, j int) bool {
		if cands[order[i]].pct != cands[order[j]].pct {
			return cands[order[i]].pct < cands[order[j]].pct
		}
		return cands[order[i]].code < cands[order[j]].code
	})

	total := float64(len(cands))
	var picks []Pick
	for i := 0; i < len(order); {
		j := i
		for j+1 < len(order) && cands[order[j+1]].pct == cands[order[i]].pct {
			j++
		}
		avgRank := (float64(i+1) + float64(j+1)) / 2.0
		rps := (avgRank / total) * 100.0
		for k := i; k <= j; k++ {
			c := cands[order[k]]
			if rps >= threshold && c.close >= c.maxHigh*nearHighRatio {
				picks = append(picks, Pick{
					Code:   c.code,
					Score:  rps,
					Reason: fmt.Sprintf("rps %.2f >= %.2f, close %.4f >= %.2f%% of %d-bar high %.4f", rps, threshold, c.close, nearHighRatio*100, period, c.maxHigh),
					Meta: map[string]any{
						"period":          period,
						"pct":             c.pct,
						"rps":             rps,
						"close":           c.close,
						"max_high":        c.maxHigh,
						"near_high_ratio": nearHighRatio,
					},
				})
			}
		}
		i = j + 1
	}
	return picks, nil
}
