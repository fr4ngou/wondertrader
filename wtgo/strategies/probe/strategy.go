package probe

import (
	"fmt"

	"wondertrader/wtgo/pkg/cta"
)

// Config configures the diagnostic probe strategy used to verify slice ownership,
// deep-copy integrity, monotonic close times, no-lookahead, and optional error exit.
type Config struct {
	Name         string
	Code         string
	Period       string
	BarCnt       uint32
	FailOnCalcN  int  // if > 0, return an error on the N-th OnCalculate call
	PanicOnCalcN int  // if > 0, panic on the N-th OnCalculate call
	SubmitOnCalc bool // if true, submit target qty=N*100 on each OnCalculate call
}

type retainedSlice struct {
	label    string
	bars     []cta.Bar
	snapshot []cta.Bar
}

// Report summarizes all invariants checked by Probe.
type Report struct {
	RetainedSlices    int      `json:"retained_slices"`
	RetainedBarsTotal int      `json:"retained_bars_total"`
	OnBarCount        int      `json:"on_bar_count"`
	OnCalcCount       int      `json:"on_calc_count"`
	MaxBarCloseTime   uint64   `json:"max_bar_close_time"`
	MaxScheduleTime   uint64   `json:"max_schedule_time"`
	IntegrityErrors   []string `json:"integrity_errors,omitempty"`
	LookaheadErrors   []string `json:"lookahead_errors,omitempty"`
}

type Strategy struct {
	cfg      Config
	retained []retainedSlice
	report   Report
}

func New(cfg Config) (*Strategy, error) {
	norm, err := cta.NormalizePeriod(cfg.Period)
	if err != nil {
		return nil, err
	}
	cfg.Period = norm
	if cfg.Name == "" {
		cfg.Name = "go_probe"
	}
	return &Strategy{cfg: cfg}, nil
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) retain(label string, bars []cta.Bar) {
	snap := make([]cta.Bar, len(bars))
	copy(snap, bars)
	s.retained = append(s.retained, retainedSlice{label: label, bars: bars, snapshot: snap})
	s.report.RetainedSlices++
	s.report.RetainedBarsTotal += len(bars)
}

func (s *Strategy) VerifyRetained() error {
	for _, item := range s.retained {
		if len(item.bars) != len(item.snapshot) {
			msg := fmt.Sprintf("slice length mutated for %s: got %d want %d", item.label, len(item.bars), len(item.snapshot))
			s.report.IntegrityErrors = append(s.report.IntegrityErrors, msg)
			return fmt.Errorf("%s", msg)
		}
		for i := range item.bars {
			if item.bars[i] != item.snapshot[i] {
				msg := fmt.Sprintf("slice element mutated for %s[%d]: got %+v want %+v", item.label, i, item.bars[i], item.snapshot[i])
				s.report.IntegrityErrors = append(s.report.IntegrityErrors, msg)
				return fmt.Errorf("%s", msg)
			}
		}
	}
	return nil
}

func (s *Strategy) Report() Report { return s.report }

func (s *Strategy) OnInit(ctx cta.Context) error {
	bars, err := ctx.RegisterMainBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	s.retain("init", bars)
	return nil
}

func (s *Strategy) OnSessionBegin(ctx cta.Context, tradingDate uint32) error { return nil }

func (s *Strategy) OnBar(ctx cta.Context, key cta.SeriesKey, bar cta.Bar) error {
	s.report.OnBarCount++
	s.retain(fmt.Sprintf("on_bar_%d", bar.CloseTime), []cta.Bar{bar})
	return nil
}

func (s *Strategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	s.report.OnCalcCount++
	if s.cfg.SubmitOnCalc {
		if err := ctx.SetTargetPosition(s.cfg.Code, float64(s.report.OnCalcCount)*100.0, "probe"); err != nil {
			return err
		}
	}
	if s.cfg.PanicOnCalcN > 0 && s.report.OnCalcCount == s.cfg.PanicOnCalcN {
		panic(fmt.Sprintf("injected probe panic on calc #%d", s.report.OnCalcCount))
	}
	if s.cfg.FailOnCalcN > 0 && s.report.OnCalcCount == s.cfg.FailOnCalcN {
		return fmt.Errorf("injected probe error on calc #%d", s.report.OnCalcCount)
	}
	bars, err := ctx.GetBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	sched := cta.ScheduleCloseTime(s.cfg.Period, curDate, curTime)
	if sched > s.report.MaxScheduleTime {
		s.report.MaxScheduleTime = sched
	}
	for _, b := range bars {
		if b.CloseTime > s.report.MaxBarCloseTime {
			s.report.MaxBarCloseTime = b.CloseTime
		}
		if b.CloseTime > sched {
			msg := fmt.Sprintf("lookahead: bar=%d > sched=%d", b.CloseTime, sched)
			s.report.LookaheadErrors = append(s.report.LookaheadErrors, msg)
			return fmt.Errorf("%s", msg)
		}
	}
	s.retain(fmt.Sprintf("calc_%d_%d", curDate, curTime), bars)
	return s.VerifyRetained()
}

func (s *Strategy) OnSessionEnd(ctx cta.Context, tradingDate uint32) error {
	return s.VerifyRetained()
}
