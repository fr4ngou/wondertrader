package signallab

import (
	"fmt"

	"wondertrader/wtgo/pkg/cta"
)

// Config matches strategies/wtpy_demos/cta_signal_lab/strategy.py.
type Config struct {
	Name   string
	Code   string
	Rule   string // "ma" or "breakout"
	Window int
	Period string
	BarCnt uint32
	Lot    float64
}

type Strategy struct {
	cfg Config
}

func New(cfg Config) (*Strategy, error) {
	if cfg.Rule != "ma" && cfg.Rule != "breakout" {
		return nil, fmt.Errorf("rule must be 'ma' or 'breakout', got %q", cfg.Rule)
	}
	if cfg.Window < 2 || uint32(cfg.Window) >= cfg.BarCnt {
		return nil, fmt.Errorf("window (%d) must be >= 2 and < barCnt (%d)", cfg.Window, cfg.BarCnt)
	}
	if _, err := cta.NormalizePeriod(cfg.Period); err != nil {
		return nil, err
	}
	if cfg.Name == "" {
		cfg.Name = "go_signal_lab"
	}
	return &Strategy{cfg: cfg}, nil
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) OnInit(ctx cta.Context) error {
	_, err := ctx.RegisterMainBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	ctx.Log(cta.LogInfo, fmt.Sprintf("%s ready: %s, %s, window=%d", s.cfg.Name, s.cfg.Rule, s.cfg.Code, s.cfg.Window))
	return nil
}

func (s *Strategy) OnSessionBegin(ctx cta.Context, tradingDate uint32) error { return nil }
func (s *Strategy) OnBar(ctx cta.Context, key cta.SeriesKey, bar cta.Bar) error {
	return nil
}
func (s *Strategy) OnSessionEnd(ctx cta.Context, tradingDate uint32) error { return nil }

func (s *Strategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	bars, err := ctx.GetBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	if len(bars) <= s.cfg.Window {
		return nil
	}
	n := len(bars)
	price := bars[n-1].Close
	start := n - s.cfg.Window - 1
	end := n - 1

	var target bool
	if s.cfg.Rule == "ma" {
		sum := 0.0
		for i := start; i < end; i++ {
			sum += bars[i].Close
		}
		target = price > sum/float64(s.cfg.Window)
	} else {
		maxHigh := bars[start].High
		for i := start + 1; i < end; i++ {
			if bars[i].High > maxHigh {
				maxHigh = bars[i].High
			}
		}
		target = price > maxHigh
	}

	qty := 0.0
	if target {
		qty = s.cfg.Lot
	}
	if s.cfg.Lot > 0 {
		return ctx.SetTargetPosition(s.cfg.Code, qty, s.cfg.Rule)
	}
	return nil
}
