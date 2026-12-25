package screener

import "fmt"

func init() {
	MustRegister(&maVolumeScreener{})
}

// maVolumeScreener selects symbols closing bullishly above SMA with expanding volume.
type maVolumeScreener struct{}

func (p *maVolumeScreener) Name() string { return "ma_volume" }
func (p *maVolumeScreener) Description() string {
	return "Bullish close above SMA with volume expansion vs prior average"
}

func maVolumeParams(opts Options) (maWindow, volWindow int, volMult float64) {
	maWindow = ParamInt(opts.Params, "ma_window", 20)
	if maWindow < 2 {
		maWindow = 2
	}
	volWindow = ParamInt(opts.Params, "vol_window", 5)
	if volWindow < 1 {
		volWindow = 1
	}
	volMult = ParamFloat(opts.Params, "vol_mult", 1.5)
	if volMult < 0 {
		volMult = 0
	}
	return maWindow, volWindow, volMult
}

func (p *maVolumeScreener) Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	maWindow, volWindow, volMult := maVolumeParams(opts)
	need := maWindow
	if volWindow+1 > need {
		need = volWindow + 1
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

		var closeSum float64
		for i := n - maWindow; i < n; i++ {
			closeSum += bars[i].Close
		}
		sma := closeSum / float64(maWindow)

		var volSum float64
		for i := n - 1 - volWindow; i < n-1; i++ {
			volSum += bars[i].Volume
		}
		avgVol := volSum / float64(volWindow)
		if avgVol <= 0 || !isFinite(sma) || !isFinite(avgVol) {
			continue
		}

		if last.Close <= sma || last.Close <= last.Open || last.Volume < volMult*avgVol {
			continue
		}
		ratio := last.Volume / avgVol
		picks = append(picks, Pick{
			Code:   code,
			Score:  ratio,
			Reason: fmt.Sprintf("close %.4f > sma%d %.4f, vol %.2fx >= %.2fx", last.Close, maWindow, sma, ratio, volMult),
			Meta: map[string]any{
				"ma_window":  maWindow,
				"vol_window": volWindow,
				"vol_mult":   volMult,
				"sma":        sma,
				"avg_vol":    avgVol,
				"vol_ratio":  ratio,
				"close":      last.Close,
			},
		})
	}
	return picks, nil
}
