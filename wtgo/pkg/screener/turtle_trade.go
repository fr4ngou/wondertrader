package screener

import "fmt"

func init() {
	MustRegister(&turtleTradeScreener{})
}

// turtleTradeScreener selects symbols breaking above the prior N-bar high on a bullish bar
// meeting minimum turnover.
type turtleTradeScreener struct{}

func (p *turtleTradeScreener) Name() string { return "turtle_trade" }
func (p *turtleTradeScreener) Description() string {
	return "N-day high breakout on a bullish bar with minimum turnover filter"
}

func turtleTradeParams(opts Options) (window int, minTurnover float64) {
	window = ParamInt(opts.Params, "window", 20)
	if window < 2 {
		window = 2
	}
	minTurnover = ParamFloat(opts.Params, "min_turnover", 1e8)
	if minTurnover < 0 {
		minTurnover = 0
	}
	return window, minTurnover
}

func (p *turtleTradeScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	window, minTurnover := turtleTradeParams(opts)
	minBars := uint32(window + 1)
	var picks []Pick

	for _, code := range uniqueUniverse(universe) {
		bars, err := FetchBars(ctx, code, minBars, opts)
		if err != nil || len(bars) < int(minBars) {
			continue
		}
		n := len(bars)
		last := bars[n-1]
		prev := bars[n-2]

		highN := bars[n-1-window].High
		for i := n - window; i < n-1; i++ {
			if bars[i].High > highN {
				highN = bars[i].High
			}
		}

		if last.Close <= highN {
			continue
		}
		if minTurnover > 0 && last.Money < minTurnover {
			continue
		}
		if !(last.Close > last.Open && last.Close > prev.Close) {
			continue
		}

		score := last.Money
		if score == 0 {
			score = last.Volume
		}
		picks = append(picks, Pick{
			Code:   code,
			Score:  score,
			Reason: fmt.Sprintf("close %.4f > %d-bar high %.4f", last.Close, window, highN),
			Meta: map[string]any{
				"window":       window,
				"high_n":       highN,
				"close":        last.Close,
				"prev_close":   prev.Close,
				"money":        last.Money,
				"volume":       last.Volume,
				"min_turnover": minTurnover,
			},
		})
	}
	return picks, nil
}
