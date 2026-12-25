package registry

import (
	"encoding/json"
	"math"
	"testing"
)

func TestRegistryBuiltinsAndAliases(t *testing.T) {
	entries := List()
	if len(entries) < 5 {
		t.Fatalf("expected at least 5 built-in strategies, got %d: %+v", len(entries), entries)
	}
	for i := 1; i < len(entries); i++ {
		prev, cur := entries[i-1], entries[i]
		if prev.Engine > cur.Engine || (prev.Engine == cur.Engine && prev.Name >= cur.Name) {
			t.Fatalf("List() not sorted by engine, name: %+v", entries)
		}
	}

	for _, tc := range []struct {
		engine string
		name   string
	}{
		{"cta", "macdcross"},
		{"cta", "dualthrust"},
		{"cta", "signallab"},
		{"cta", "probe"},
		{"hft", "hftdemo"},
	} {
		if !Has(tc.engine, tc.name) {
			t.Fatalf("expected Has(%q, %q) == true", tc.engine, tc.name)
		}
	}
	if Has("cta", "nonexistent") || Has("sel", "macdcross") {
		t.Fatal("unexpected Has() true for unknown strategy/engine")
	}

	// macdcross with snake_case aliases and JSON-like float64 numbers
	sMACD, err := BuildCTA(MemberSpec{
		InstanceName: "macd_1",
		Entrypoint:   "macdcross",
		Engine:       "cta",
		Instruments:  []string{"SSE.ETF.510300"},
		Lot:          200,
		Parameters: map[string]interface{}{
			"period":     "d1",
			"bar_cnt":    float64(80),
			"fast":       float64(10),
			"slow":       float64(20),
			"signal":     float64(6),
			"sma_window": float64(7),
			"ema_window": float64(9),
		},
	})
	if err != nil {
		t.Fatalf("BuildCTA macdcross failed: %v", err)
	}
	if sMACD.Name() != "macd_1" {
		t.Fatalf("unexpected name: %s", sMACD.Name())
	}

	// dualthrust with snake_case aliases and code in parameters
	sDT, err := BuildCTA(MemberSpec{
		InstanceName: "dt_1",
		Entrypoint:   "dualthrust",
		Engine:       "cta",
		Lot:          300,
		Parameters: map[string]interface{}{
			"code":       "SZSE.STK.000001",
			"period":     "m5",
			"bar_cnt":    int64(40),
			"days":       "20",
			"k1":         0.2,
			"k2":         0.3,
			"is_for_stk": "true",
		},
	})
	if err != nil {
		t.Fatalf("BuildCTA dualthrust failed: %v", err)
	}
	if sDT.Name() != "dt_1" {
		t.Fatalf("unexpected name: %s", sDT.Name())
	}

	// signallab with window alias
	sSL, err := BuildCTA(MemberSpec{
		InstanceName: "sl_1",
		Entrypoint:   "signallab",
		Engine:       "cta",
		Instruments:  []string{"SSE.ETF.510050"},
		Parameters: map[string]interface{}{
			"rule":    "breakout",
			"window":  float64(10),
			"barCnt":  float64(60),
			"period":  "d1",
			"lot":     float64(500),
		},
	})
	if err != nil {
		t.Fatalf("BuildCTA signallab failed: %v", err)
	}
	if sSL.Name() != "sl_1" {
		t.Fatalf("unexpected name: %s", sSL.Name())
	}

	// probe
	sProbe, err := BuildCTA(MemberSpec{
		InstanceName: "probe_1",
		Entrypoint:   "probe",
		Engine:       "cta",
		Instruments:  []string{"SSE.ETF.510300"},
		Parameters: map[string]interface{}{
			"period":         "m5",
			"bar_cnt":        30,
			"submit_on_calc": true,
		},
	})
	if err != nil {
		t.Fatalf("BuildCTA probe failed: %v", err)
	}
	if sProbe.Name() != "probe_1" {
		t.Fatalf("unexpected name: %s", sProbe.Name())
	}

	// hftdemo
	sHFT, err := BuildHFT(MemberSpec{
		InstanceName: "hft_1",
		Entrypoint:   "hftdemo",
		Engine:       "hft",
		Instruments:  []string{"CFFEX.IF.HOT"},
		Lot:          2,
		Parameters: map[string]interface{}{
			"exp_secs":  float64(8),
			"offset":    float64(1),
			"freq":      float64(5),
			"pricetick": 0.2,
			"sub_l2":    true,
		},
	})
	if err != nil {
		t.Fatalf("BuildHFT hftdemo failed: %v", err)
	}
	if sHFT.Name() != "hft_1" {
		t.Fatalf("unexpected name: %s", sHFT.Name())
	}

	// Errors for unknown / engine mismatch
	if _, err := BuildCTA(MemberSpec{Entrypoint: "does_not_exist", Engine: "cta"}); err == nil {
		t.Fatal("expected error for unknown CTA strategy")
	}
	if _, err := BuildHFT(MemberSpec{Entrypoint: "does_not_exist", Engine: "hft"}); err == nil {
		t.Fatal("expected error for unknown HFT strategy")
	}
	if _, err := BuildCTA(MemberSpec{Entrypoint: "macdcross", Engine: "hft"}); err == nil {
		t.Fatal("expected error on engine mismatch")
	}
	if _, err := BuildHFT(MemberSpec{Entrypoint: "hftdemo", Engine: "cta"}); err == nil {
		t.Fatal("expected error on engine mismatch")
	}

	// Param helpers coverage
	params := map[string]interface{}{
		"s":  "abc",
		"i":  json.Number("42"),
		"f":  "3.5",
		"b1": float64(1),
		"b2": "false",
	}
	if ParamString(params, "s", "x") != "abc" || ParamString(params, "missing", "x") != "x" {
		t.Fatal("ParamString mismatch")
	}
	if ParamInt(params, "i", 0) != 42 || ParamInt(params, "missing", 7) != 7 {
		t.Fatal("ParamInt mismatch")
	}
	if ParamFloat(params, "f", 0) != 3.5 || ParamFloat(params, "missing", 1.25) != 1.25 {
		t.Fatal("ParamFloat mismatch")
	}
	if !ParamBool(params, "b1", false) || ParamBool(params, "b2", true) || !ParamBool(params, "missing", true) {
		t.Fatal("ParamBool mismatch")
	}
}

func TestRegistryValidationAndFallbacks(t *testing.T) {
	// NaN / Inf rejected in ParamFloat and ParamInt
	nanParams := map[string]interface{}{
		"nan_f":  math.NaN(),
		"inf_f":  math.Inf(1),
		"ninf_f": math.Inf(-1),
		"nan_s":  "NaN",
		"inf_s":  "Inf",
	}
	for _, k := range []string{"nan_f", "inf_f", "ninf_f", "nan_s", "inf_s"} {
		if got := ParamFloat(nanParams, k, 2.5); got != 2.5 {
			t.Fatalf("ParamFloat(%s) = %v, want fallback 2.5", k, got)
		}
		if got := ParamInt(nanParams, k, 7); got != 7 {
			t.Fatalf("ParamInt(%s) = %v, want fallback 7", k, got)
		}
	}

	// Empty string in primary key falls through to alias key
	aliasParams := map[string]interface{}{
		"barCnt":   "",
		"bar_cnt":  25,
		"sma_win":  "   ",
		"sma_window": 9,
		"isForStk": "",
		"is_for_stk": "true",
		"expsecs":  "",
		"exp_secs": 12,
	}
	if got := firstInt(aliasParams, 99, "barCnt", "bar_cnt"); got != 25 {
		t.Fatalf("firstInt alias fallback got %d, want 25", got)
	}
	if got := firstInt(aliasParams, 99, "sma_win", "sma_window"); got != 9 {
		t.Fatalf("firstInt alias fallback got %d, want 9", got)
	}
	if got := firstBool(aliasParams, false, "isForStk", "is_for_stk"); !got {
		t.Fatal("firstBool alias fallback got false, want true")
	}
	if got := firstInt(aliasParams, 99, "expsecs", "exp_secs"); got != 12 {
		t.Fatalf("firstInt exp_secs alias fallback got %d, want 12", got)
	}

	// Negative / zero barCnt rejected in all CTA builders
	for _, ep := range []string{"macdcross", "dualthrust", "signallab", "probe"} {
		for _, badCnt := range []int{0, -5} {
			_, err := BuildCTA(MemberSpec{
				InstanceName: "bad_" + ep,
				Entrypoint:   ep,
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"barCnt": badCnt,
				},
			})
			if err == nil {
				t.Fatalf("expected error for %s with barCnt=%d", ep, badCnt)
			}
		}
	}

	// lot: 0 or negative in Parameters is ignored by defaultLot
	if got := defaultLot(MemberSpec{Lot: 200, Parameters: map[string]interface{}{"lot": 0}}, 100); got != 200 {
		t.Fatalf("defaultLot with lot=0 got %v, want 200", got)
	}
	if got := defaultLot(MemberSpec{Parameters: map[string]interface{}{"lot": -10}}, 100); got != 100 {
		t.Fatalf("defaultLot with lot=-10 got %v, want 100", got)
	}
	if got := defaultLot(MemberSpec{Lot: 200, Parameters: map[string]interface{}{"lot": 300}}, 100); got != 300 {
		t.Fatalf("defaultLot with positive lot=300 got %v, want 300", got)
	}
}
