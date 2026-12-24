package macdcross

import (
	"fmt"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/indicator"
)

// Config configures the TA-Lib-backed MACD + SMA + EMA CTA strategy.
// Note: this package imports ZERO third-party indicator types.
type Config struct {
	Name   string
	Code   string
	Period string
	BarCnt uint32
	Fast   int
	Slow   int
	Signal int
	SMAWin int
	EMAWin int
	Lot    float64
}

// Strategy goes long when MACD DIF > Signal and flat otherwise once all indicators are ready.
type Strategy struct {
	cfg   Config
	key   cta.SeriesKey
	chain *indicator.Chain
}

func New(cfg Config) (*Strategy, error) {
	if cfg.Name == "" {
		cfg.Name = "macd_cross"
	}
	if cfg.Fast <= 0 {
		cfg.Fast = 5
	}
	if cfg.Slow <= 0 {
		cfg.Slow = 12
	}
	if cfg.Signal <= 0 {
		cfg.Signal = 4
	}
	if cfg.SMAWin <= 0 {
		cfg.SMAWin = 5
	}
	if cfg.EMAWin <= 0 {
		cfg.EMAWin = 5
	}
	if cfg.Lot <= 0 {
		cfg.Lot = 100
	}
	if cfg.BarCnt == 0 {
		cfg.BarCnt = 60
	}
	key, err := cta.MakeSeriesKey(cfg.Code, cfg.Period)
	if err != nil {
		return nil, err
	}
	ch := indicator.NewChain()
	h, err := ch.RegisterSeriesKey(key)
	if err != nil {
		return nil, err
	}
	if err := h.BindSMA("sma", cfg.SMAWin); err != nil {
		return nil, err
	}
	if err := h.BindEMA("ema", cfg.EMAWin); err != nil {
		return nil, err
	}
	if err := h.BindMACD("macd", cfg.Fast, cfg.Slow, cfg.Signal); err != nil {
		return nil, err
	}
	return &Strategy{cfg: cfg, key: key, chain: ch}, nil
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) OnInit(ctx cta.Context) error {
	bars, err := ctx.RegisterMainBars(s.cfg.Code, s.cfg.Period, s.cfg.BarCnt)
	if err != nil {
		return err
	}
	// Bind-then-warmup: Warmup freezes indicator bindings and processes historical bars synchronously.
	if _, _, err := s.chain.Warmup(s.key, bars); err != nil {
		return err
	}
	ctx.SetChartKline(s.key.WTCode(), s.key.Period)
	ctx.RegisterIndex("MACD", 1)
	ctx.RegisterIndexLine("MACD", "DIF", 0)
	ctx.RegisterIndexLine("MACD", "DEA", 0)
	ctx.AddIndexBaseline("MACD", "DIF", 0)
	return nil
}

func (s *Strategy) OnSessionBegin(ctx cta.Context, _ uint32) error { return nil }
func (s *Strategy) OnSessionEnd(ctx cta.Context, _ uint32) error   { return nil }

func (s *Strategy) OnBar(ctx cta.Context, key cta.SeriesKey, bar cta.Bar) error {
	if key != s.key {
		return nil
	}
	_, _, err := s.chain.OnBar(key, bar)
	return err
}

func (s *Strategy) OnCalculate(ctx cta.Context, curDate, curTime uint32) error {
	snap, st, err := s.chain.EnsureBarAndSnapshot(ctx, s.key, curDate, curTime)
	if err != nil {
		return err
	}
	if st == indicator.StatusSkippedMissing || !snap.Ready() {
		return nil
	}
	m := snap.MACD["macd"]
	ctx.SetIndexValue("MACD", "DIF", m.DIF)
	ctx.SetIndexValue("MACD", "DEA", m.Signal)

	target := 0.0
	tag := "macd_flat"
	if m.DIF > m.Signal {
		target = s.cfg.Lot
		tag = "macd_long"
	}
	ctx.Log(cta.LogDebug, fmt.Sprintf("t=%d dif=%.5f dea=%.5f sma=%.5f ema=%.5f target=%.0f",
		snap.CloseTime, m.DIF, m.Signal, snap.SMA["sma"].Value, snap.EMA["ema"].Value, target))
	return ctx.SetTargetPosition(s.key.WTCode(), target, tag)
}
