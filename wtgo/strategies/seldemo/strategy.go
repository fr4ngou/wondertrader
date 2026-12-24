package seldemo

import (
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/sel"
)

// Config configures a cross-sectional selector across multiple symbols.
type Config struct {
	Name   string
	Codes  []string
	Period string
	Window uint32
	Lot    float64
}

// Strategy selects the single strongest symbol above its simple moving average on each scheduled run.
type Strategy struct {
	cfg Config
}

func New(cfg Config) *Strategy {
	if cfg.Name == "" {
		cfg.Name = "sel_demo"
	}
	if cfg.Period == "" {
		cfg.Period = "d1"
	}
	if cfg.Window == 0 {
		cfg.Window = 5
	}
	if cfg.Lot <= 0 {
		cfg.Lot = 100
	}
	return &Strategy{cfg: cfg}
}

func (s *Strategy) Name() string                                           { return s.cfg.Name }
func (s *Strategy) OnInit(ctx sel.Context) error                           { return nil }
func (s *Strategy) OnSessionBegin(ctx sel.Context, _ uint32) error         { return nil }
func (s *Strategy) OnSessionEnd(ctx sel.Context, _ uint32) error           { return nil }
func (s *Strategy) OnBar(ctx sel.Context, _, _ string, _ cta.Bar) error    { return nil }
func (s *Strategy) OnTick(ctx sel.Context, _ string, _ cta.Tick) error     { return nil }

func (s *Strategy) OnCalculate(ctx sel.Context, curDate, curTime uint32) error {
	bestCode := ""
	bestMom := -1e18
	for _, code := range s.cfg.Codes {
		bars, err := ctx.GetBars(code, s.cfg.Period, s.cfg.Window)
		if err != nil {
			return err
		}
		if uint32(len(bars)) < s.cfg.Window {
			continue
		}
		sum := 0.0
		for _, b := range bars {
			sum += b.Close
		}
		ma := sum / float64(len(bars))
		if ma <= 0 {
			continue
		}
		mom := (bars[len(bars)-1].Close - ma) / ma
		if mom > bestMom {
			bestMom = mom
			bestCode = code
		}
	}
	for _, code := range s.cfg.Codes {
		target := 0.0
		tag := "sel_flat"
		if code == bestCode && bestMom > 0 {
			target = s.cfg.Lot
			tag = "sel_pick"
		}
		if err := ctx.SetPosition(code, target, tag); err != nil {
			return err
		}
	}
	return nil
}
