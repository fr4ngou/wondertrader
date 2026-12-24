package abi

import (
	"fmt"
	"strconv"
	"strings"
)

// Expected layout matching src/Includes/WTSStruct.h (#pragma pack(push, 8))
// and verified against WtAbiProbe stdout on Linux x86_64 ABI 12.
const (
	ExpectedABIRevision = 12

	WTSBarStructSize   = 88
	WTSBarOffsetDate   = 0
	WTSBarOffsetTime   = 8
	WTSBarOffsetOpen   = 16
	WTSBarOffsetHigh   = 24
	WTSBarOffsetLow    = 32
	WTSBarOffsetClose  = 40
	WTSBarOffsetSettle = 48
	WTSBarOffsetMoney  = 56
	WTSBarOffsetVol    = 64
	WTSBarOffsetHold   = 72
	WTSBarOffsetAdd    = 80

	WTSTickStructSize        = 512
	WTSTickOffsetExchg       = 0
	WTSTickOffsetCode        = 16
	WTSTickOffsetPrice       = 48
	WTSTickOffsetTradingDate = 152
	WTSTickOffsetActionDate  = 156
	WTSTickOffsetActionTime  = 160
	WTSTickOffsetBidPrices   = 192
	WTSTickOffsetAskPrices   = 272
	WTSTickOffsetBidQty      = 352
	WTSTickOffsetAskQty      = 432

	WTSTransStructSize     = 112
	WTSTransOffsetIndex    = 64
	WTSTransOffsetVolume   = 88
	WTSTransOffsetBidOrder = 104

	WTSOrdDtlStructSize  = 96
	WTSOrdDtlOffsetIndex = 64
	WTSOrdDtlOffsetOType = 88

	WTSOrdQueStructSize    = 280
	WTSOrdQueOffsetPrice   = 64
	WTSOrdQueOffsetVolumes = 80
)

// ExpectedProbeValues returns all 5 struct checks matching WtAbiProbe stdout.
func ExpectedProbeValues() map[string]map[string]int {
	return map[string]map[string]int{
		"WTSBarStruct": {
			"sizeof": WTSBarStructSize,
			"time":   WTSBarOffsetTime,
			"open":   WTSBarOffsetOpen,
			"vol":    WTSBarOffsetVol,
			"add":    WTSBarOffsetAdd,
		},
		"WTSTickStruct": {
			"sizeof":       WTSTickStructSize,
			"price":        WTSTickOffsetPrice,
			"trading_date": WTSTickOffsetTradingDate,
			"action_time":  WTSTickOffsetActionTime,
			"bid_prices":   WTSTickOffsetBidPrices,
			"ask_qty":      WTSTickOffsetAskQty,
		},
		"WTSTransStruct": {
			"sizeof":   WTSTransStructSize,
			"index":    WTSTransOffsetIndex,
			"volume":   WTSTransOffsetVolume,
			"bidorder": WTSTransOffsetBidOrder,
		},
		"WTSOrdDtlStruct": {
			"sizeof": WTSOrdDtlStructSize,
			"index":  WTSOrdDtlOffsetIndex,
			"otype":  WTSOrdDtlOffsetOType,
		},
		"WTSOrdQueStruct": {
			"sizeof":  WTSOrdQueStructSize,
			"price":   WTSOrdQueOffsetPrice,
			"volumes": WTSOrdQueOffsetVolumes,
		},
	}
}

// VerifyAgainstProbeOutput parses stdout produced by WtAbiProbe and verifies
// all 5 WT struct size/offset entries match the Go bridge.
func VerifyAgainstProbeOutput(stdout string) error {
	expected := ExpectedProbeValues()
	seen := make(map[string]map[string]bool)
	for s := range expected {
		seen[s] = make(map[string]bool)
	}

	lines := strings.Split(stdout, "\n")
	for _, raw := range lines {
		line := strings.TrimSpace(raw)
		if line == "" {
			continue
		}
		parts := strings.Fields(line)
		if len(parts) != 3 {
			return fmt.Errorf("unexpected WtAbiProbe line %q", raw)
		}
		structName, field, valStr := parts[0], parts[1], parts[2]
		val, err := strconv.Atoi(valStr)
		if err != nil {
			return fmt.Errorf("invalid integer in WtAbiProbe line %q: %w", raw, err)
		}
		fields, ok := expected[structName]
		if !ok {
			continue
		}
		want, ok := fields[field]
		if !ok {
			continue
		}
		if val != want {
			return fmt.Errorf("ABI mismatch %s.%s: probe=%d go=%d", structName, field, val, want)
		}
		seen[structName][field] = true
	}

	for structName, fields := range expected {
		for field := range fields {
			if !seen[structName][field] {
				return fmt.Errorf("missing WtAbiProbe entry %s.%s", structName, field)
			}
		}
	}
	return nil
}
