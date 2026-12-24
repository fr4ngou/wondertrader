package dualthrust

import (
	"fmt"
	"math"

	"wondertrader/wtgo/pkg/cta"
)

// Config matches strategies/wtpy_demos/cta/DualThrust.py.
type Config struct {
	Name     string
	Code     string
	Period   string
	BarCnt   uint32
	Days     int
	K1       float64
	K2       float64
	IsForStk bool
	Lot      float64
}

type Strategy struct {
	cfg Config
}

func New(cfg Config) (*Strategy, error) {
	if cfg.Days < 2 {
		return nil, fmt.Errorf("days (%d) must be >= 2", cfg.Days)
	}
	if uint32(cfg.Days) > cfg.BarCnt {
		return nil, fmt.Errorf("barCnt (%d) must cover days (%d)", cfg.BarCnt, cfg.Days)
	}
	norm, err := cta.NormalizePeriod(cfg.Period)
	if err != nil {
		return nil, err
	}
	cfg.Period = norm
	if cfg.Name == "" {
		cfg.Name = "go_dualthrust"
	}
	if cfg.Lot <= 0 {
		cfg.Lot = 1
	}
	return &Strategy{cfg: cfg}, nil
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) OnInit(ctx cta.Context) error {
	_, err := ctx.RegisterMainBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	ctx.Log(cta.LogInfo, "DualThrust inited")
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
	days := s.cfg.Days
	if len(bars) < days {
		return nil
	}

	n := len(bars)
	start := n - days
	end := n - 1 // Python slice [-days:-1]

	hh := bars[start].High
	hc := bars[start].Close
	ll := bars[start].Low
	lc := bars[start].Close
	for i := start + 1; i < end; i++ {
		if bars[i].High > hh {
			hh = bars[i].High
		}
		if bars[i].Close > hc {
			hc = bars[i].Close
		}
		if bars[i].Low < ll {
			ll = bars[i].Low
		}
		if bars[i].Close < lc {
			lc = bars[i].Close
		}
	}

	openpx := bars[n-1].Open
	highpx := bars[n-1].High
	lowpx := bars[n-1].Low
	span := math.Max(hh-lc, hc-ll)
	upperBound := openpx + s.cfg.K1*span
	lowerBound := openpx - s.cfg.K2*span

	trdUnit := 1.0
	if s.cfg.IsForStk {
		trdUnit = s.cfg.Lot
	}

	totalPos := ctx.GetPosition(s.cfg.Code, false, "")
	curPos := totalPos / trdUnit

	if curPos == 0 {
		if highpx >= upperBound {
			return ctx.SetTargetPosition(s.cfg.Code, trdUnit, "enterlong")
		}
		if lowpx <= lowerBound && !s.cfg.IsForStk {
			return ctx.SetTargetPosition(s.cfg.Code, -trdUnit, "entershort")
		}
	} else if curPos > 0 {
		if lowpx <= lowerBound {
			// Match CtaMocker::stra_exit_long T+1 check:
			// intraday bars only exit valid (unfrozen) position; close bar exits all.
			isLastBarOfDay := len(s.cfg.Period) > 0 && s.cfg.Period[0] == 'd' || curTime >= 1500
			onlyValid := s.cfg.IsForStk && !isLastBarOfDay
			exitable := ctx.GetPosition(s.cfg.Code, onlyValid, "")
			if exitable <= 0 {
				return nil
			}
			maxQty := math.Min(exitable, trdUnit)
			return ctx.SetTargetPosition(s.cfg.Code, totalPos-maxQty, "exitlong")
		}
	} else {
		if highpx >= upperBound && !s.cfg.IsForStk {
			return ctx.SetTargetPosition(s.cfg.Code, 0, "exitshort")
		}
	}
	return nil
}
