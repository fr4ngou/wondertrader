package registry

import (
	"fmt"
	"strings"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/strategies/dualthrust"
	"wondertrader/wtgo/strategies/hftdemo"
	"wondertrader/wtgo/strategies/macdcross"
	"wondertrader/wtgo/strategies/probe"
	"wondertrader/wtgo/strategies/signallab"
)

func init() {
	RegisterCTA("macdcross", "MACD + SMA + EMA crossover CTA strategy", buildMACDCross)
	RegisterCTA("dualthrust", "DualThrust breakout CTA strategy", buildDualThrust)
	RegisterCTA("signallab", "SignalLab MA/breakout CTA strategy", buildSignalLab)
	RegisterCTA("probe", "Diagnostic invariant-checking CTA probe strategy", buildProbe)
	RegisterHFT("hftdemo", "Micro-price imbalance HFT demo strategy", buildHFTDemo)
}

func firstString(params map[string]interface{}, def string, keys ...string) string {
	for _, k := range keys {
		if params != nil {
			if _, ok := params[k]; ok {
				if s := ParamString(params, k, ""); s != "" {
					return s
				}
			}
		}
	}
	return def
}

func firstInt(params map[string]interface{}, def int, keys ...string) int {
	for _, k := range keys {
		if params != nil {
			if v, ok := params[k]; ok {
				if parsed, okParse := parseInt(v); okParse {
					return parsed
				}
			}
		}
	}
	return def
}

func firstFloat(params map[string]interface{}, def float64, keys ...string) float64 {
	for _, k := range keys {
		if params != nil {
			if v, ok := params[k]; ok {
				if parsed, okParse := parseFloat(v); okParse {
					return parsed
				}
			}
		}
	}
	return def
}

func firstBool(params map[string]interface{}, def bool, keys ...string) bool {
	for _, k := range keys {
		if params != nil {
			if v, ok := params[k]; ok {
				if parsed, okParse := parseBool(v); okParse {
					return parsed
				}
			}
		}
	}
	return def
}

func defaultLot(spec MemberSpec, fallback float64) float64 {
	defLot := fallback
	if spec.Lot > 0 {
		defLot = float64(spec.Lot)
	}
	if lot := firstFloat(spec.Parameters, 0, "lot"); lot > 0 {
		return lot
	}
	return defLot
}

func isSpotPrefix(code string) bool {
	return strings.HasPrefix(code, "SSE.") || strings.HasPrefix(code, "SZSE.")
}

func buildMACDCross(spec MemberSpec) (cta.Strategy, error) {
	code := PrimaryCode(spec)
	barCnt := firstInt(spec.Parameters, 60, "barCnt", "bar_cnt")
	if barCnt <= 0 {
		return nil, fmt.Errorf("macdcross barCnt must be > 0, got %d", barCnt)
	}
	fast := firstInt(spec.Parameters, 12, "fast")
	slow := firstInt(spec.Parameters, 26, "slow")
	signal := firstInt(spec.Parameters, 9, "signal")
	smaWin := firstInt(spec.Parameters, 5, "sma_win", "sma_window")
	emaWin := firstInt(spec.Parameters, 5, "ema_win", "ema_window")
	lot := defaultLot(spec, 100)
	period := firstString(spec.Parameters, "m5", "period")
	return macdcross.New(macdcross.Config{
		Name:   spec.InstanceName,
		Code:   code,
		Period: period,
		BarCnt: uint32(barCnt),
		Fast:   fast,
		Slow:   slow,
		Signal: signal,
		SMAWin: smaWin,
		EMAWin: emaWin,
		Lot:    lot,
	})
}

func buildDualThrust(spec MemberSpec) (cta.Strategy, error) {
	code := PrimaryCode(spec)
	if code == "" {
		return nil, fmt.Errorf("dualthrust requires instrument or code parameter")
	}
	period := firstString(spec.Parameters, "m5", "period")
	barCnt := firstInt(spec.Parameters, 50, "barCnt", "bar_cnt")
	if barCnt <= 0 {
		return nil, fmt.Errorf("dualthrust barCnt must be > 0, got %d", barCnt)
	}
	days := firstInt(spec.Parameters, 30, "days")
	k1 := firstFloat(spec.Parameters, 0.1, "k1")
	k2 := firstFloat(spec.Parameters, 0.1, "k2")
	isForStk := firstBool(spec.Parameters, isSpotPrefix(code), "isForStk", "is_for_stk")
	defLot := 1.0
	if isForStk {
		defLot = 100
	}
	lot := defaultLot(spec, defLot)
	return dualthrust.New(dualthrust.Config{
		Name:     spec.InstanceName,
		Code:     code,
		Period:   period,
		BarCnt:   uint32(barCnt),
		Days:     days,
		K1:       k1,
		K2:       k2,
		IsForStk: isForStk,
		Lot:      lot,
	})
}

func buildSignalLab(spec MemberSpec) (cta.Strategy, error) {
	code := PrimaryCode(spec)
	if code == "" {
		return nil, fmt.Errorf("signallab requires instrument or code parameter")
	}
	rule := firstString(spec.Parameters, "ma", "rule")
	days := firstInt(spec.Parameters, 5, "days", "window")
	period := firstString(spec.Parameters, "m5", "period")
	barCnt := firstInt(spec.Parameters, 50, "barCnt", "bar_cnt")
	if barCnt <= 0 {
		return nil, fmt.Errorf("signallab barCnt must be > 0, got %d", barCnt)
	}
	lot := defaultLot(spec, 100)
	return signallab.New(signallab.Config{
		Name:   spec.InstanceName,
		Code:   code,
		Rule:   rule,
		Window: days,
		Period: period,
		BarCnt: uint32(barCnt),
		Lot:    lot,
	})
}

func buildProbe(spec MemberSpec) (cta.Strategy, error) {
	code := PrimaryCode(spec)
	if code == "" {
		return nil, fmt.Errorf("probe requires instrument or code parameter")
	}
	period := firstString(spec.Parameters, "m5", "period")
	barCnt := firstInt(spec.Parameters, 50, "barCnt", "bar_cnt")
	if barCnt <= 0 {
		return nil, fmt.Errorf("probe barCnt must be > 0, got %d", barCnt)
	}
	failN := firstInt(spec.Parameters, 0, "fail_on_calc_n", "failOnCalcN")
	panicN := firstInt(spec.Parameters, 0, "panic_on_calc_n", "panicOnCalcN")
	submit := firstBool(spec.Parameters, false, "submit_on_calc", "submitOnCalc")
	return probe.New(probe.Config{
		Name:         spec.InstanceName,
		Code:         code,
		Period:       period,
		BarCnt:       uint32(barCnt),
		FailOnCalcN:  failN,
		PanicOnCalcN: panicN,
		SubmitOnCalc: submit,
	})
}

func buildHFTDemo(spec MemberSpec) (hft.Strategy, error) {
	code := PrimaryCode(spec)
	if code == "" {
		return nil, fmt.Errorf("hftdemo requires instrument or code parameter")
	}
	expSecs := firstInt(spec.Parameters, 5, "expsecs", "exp_secs", "expSecs")
	offset := firstInt(spec.Parameters, 0, "offset")
	freq := firstInt(spec.Parameters, 10, "freq")
	priceTick := firstFloat(spec.Parameters, 0.2, "pricetick", "price_tick", "priceTick")
	lot := defaultLot(spec, 1)
	subL2 := firstBool(spec.Parameters, false, "sub_l2", "subL2")
	isForStk := firstBool(spec.Parameters, isSpotPrefix(code), "is_for_stk", "isForStk")
	return hftdemo.New(hftdemo.Config{
		Name:      spec.InstanceName,
		Code:      code,
		ExpSecs:   expSecs,
		Offset:    offset,
		Freq:      freq,
		PriceTick: priceTick,
		Lot:       lot,
		SubL2:     subL2,
		IsForStk:  isForStk,
	}), nil
}
