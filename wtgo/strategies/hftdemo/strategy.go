package hftdemo

import (
	"fmt"
	"time"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
)

// Config mirrors strategies/wtpy_demos/hft/HftStraDemo.py parameters.
type Config struct {
	Name      string
	Code      string
	ExpSecs   int
	Offset    int
	Freq      int
	PriceTick float64
	Lot       float64
	SubL2     bool
	IsForStk  bool
}

// Strategy is a faithful Go port of HftStraDemo.py (micro-price imbalance strategy).
type Strategy struct {
	cfg           Config
	orders        map[uint32]struct{}
	hasLastEntry  bool
	lastEntryTime time.Time
	cancelCnt     int
	channelReady  bool
}

func New(cfg Config) *Strategy {
	if cfg.Name == "" {
		cfg.Name = "hft_demo"
	}
	if cfg.ExpSecs <= 0 {
		cfg.ExpSecs = 5
	}
	if cfg.Freq <= 0 {
		cfg.Freq = 10
	}
	if cfg.PriceTick <= 0 {
		cfg.PriceTick = 0.2 // CFFEX.IF default
	}
	if cfg.Lot <= 0 {
		cfg.Lot = 1
	}
	return &Strategy{
		cfg:    cfg,
		orders: make(map[uint32]struct{}),
	}
}

func makeWTTime(d, hm, secs uint32) time.Time {
	year := int(d / 10000)
	month := time.Month((d % 10000) / 100)
	day := int(d % 100)
	hour := int(hm / 100)
	min := int(hm % 100)
	sec := int(secs / 1000)
	nsec := int(secs%1000) * 1_000_000
	return time.Date(year, month, day, hour, min, sec, nsec, time.UTC)
}

func (s *Strategy) Name() string { return s.cfg.Name }

func (s *Strategy) OnInit(ctx hft.Context) error {
	if err := ctx.SubTicks(s.cfg.Code); err != nil {
		return err
	}
	if s.cfg.SubL2 {
		_ = ctx.SubOrdQue(s.cfg.Code)
		_ = ctx.SubOrdDtl(s.cfg.Code)
		_ = ctx.SubTrans(s.cfg.Code)
	}
	return nil
}

func (s *Strategy) OnSessionBegin(ctx hft.Context, _ uint32) error { return nil }
func (s *Strategy) OnSessionEnd(ctx hft.Context, _ uint32) error   { return nil }
func (s *Strategy) OnBar(ctx hft.Context, _, _ string, _ cta.Bar) error {
	return nil
}

func (s *Strategy) checkOrders(ctx hft.Context) {
	if len(s.orders) == 0 || !s.hasLastEntry {
		return
	}
	now := makeWTTime(ctx.GetDate(), ctx.GetTime(), ctx.GetSecs())
	if now.Sub(s.lastEntryTime).Seconds() > float64(s.cfg.ExpSecs) {
		for lid := range s.orders {
			if ctx.Cancel(lid) {
				s.cancelCnt++
				ctx.Log(cta.LogInfo, fmt.Sprintf("cancelcount -> %d", s.cancelCnt))
			}
		}
	}
}

func (s *Strategy) OnTick(ctx hft.Context, stdCode string, tick cta.Tick) error {
	if stdCode != s.cfg.Code {
		return nil
	}
	if len(s.orders) != 0 {
		s.checkOrders(ctx)
		return nil
	}
	if !s.channelReady {
		return nil
	}
	now := makeWTTime(ctx.GetDate(), ctx.GetTime(), ctx.GetSecs())
	if s.hasLastEntry && now.Sub(s.lastEntryTime).Seconds() <= float64(s.cfg.Freq) {
		return nil
	}

	aq := tick.AskQty[0]
	bq := tick.BidQty[0]
	if aq+bq <= 0 {
		return nil
	}
	price := tick.Price
	pxThry := (tick.BidPrices[0]*aq + tick.AskPrices[0]*bq) / (aq + bq)

	signal := 0
	if pxThry > price {
		signal = 1
	} else if pxThry < price {
		signal = -1
	}
	if signal == 0 {
		return nil
	}

	curPos := ctx.GetPosition(s.cfg.Code, false)
	if signal > 0 && curPos <= 0 {
		targetPx := price + s.cfg.PriceTick*float64(s.cfg.Offset)
		ids, err := ctx.Buy(s.cfg.Code, targetPx, s.cfg.Lot, "buy", 0)
		if err != nil {
			return err
		}
		for _, id := range ids {
			s.orders[id] = struct{}{}
		}
		s.lastEntryTime = now
		s.hasLastEntry = true
	} else if signal < 0 {
		if s.cfg.IsForStk {
			if curPos < s.cfg.Lot || ctx.GetPosition(s.cfg.Code, true) < s.cfg.Lot {
				return nil
			}
		} else if curPos < 0 {
			return nil
		}
		targetPx := price - s.cfg.PriceTick*float64(s.cfg.Offset)
		ids, err := ctx.Sell(s.cfg.Code, targetPx, s.cfg.Lot, "sell", 0)
		if err != nil {
			return err
		}
		for _, id := range ids {
			s.orders[id] = struct{}{}
		}
		s.lastEntryTime = now
		s.hasLastEntry = true
	}
	return nil
}

func (s *Strategy) OnChannelReady(ctx hft.Context, _ string) error {
	undone := ctx.GetUndone(s.cfg.Code)
	if undone != 0 && len(s.orders) == 0 {
		ids, err := ctx.CancelAll(s.cfg.Code, undone > 0)
		if err == nil {
			for _, id := range ids {
				s.orders[id] = struct{}{}
			}
			s.cancelCnt += len(ids)
		}
	}
	s.channelReady = true
	return nil
}

func (s *Strategy) OnChannelLost(ctx hft.Context, _ string) error {
	s.channelReady = false
	return nil
}

func (s *Strategy) OnEntrust(ctx hft.Context, localID uint32, _ string, ok bool, _, _ string) error {
	if !ok {
		delete(s.orders, localID)
	}
	return nil
}

func (s *Strategy) OnOrder(ctx hft.Context, localID uint32, _ string, _ bool, _, leftQty, _ float64, isCanceled bool, _ string) error {
	if _, ok := s.orders[localID]; !ok {
		return nil
	}
	if isCanceled || leftQty == 0 {
		delete(s.orders, localID)
		if isCanceled && s.cancelCnt > 0 {
			s.cancelCnt--
		}
	}
	return nil
}

func (s *Strategy) OnTrade(ctx hft.Context, _ uint32, _ string, _ bool, _, _ float64, _ string) error {
	return nil
}

func (s *Strategy) OnOrdQue(ctx hft.Context, _ string, _ cta.OrdQue) error { return nil }
func (s *Strategy) OnOrdDtl(ctx hft.Context, _ string, _ cta.OrdDtl) error { return nil }
func (s *Strategy) OnTrans(ctx hft.Context, _ string, _ cta.Trans) error   { return nil }
func (s *Strategy) OnPosition(ctx hft.Context, _ string, _ bool, _, _, _, _ float64) error {
	return nil
}
