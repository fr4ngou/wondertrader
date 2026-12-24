package abi

import "testing"

func TestVerifyAgainstProbeOutput(t *testing.T) {
	sample := `
WTSBarStruct sizeof 88
WTSBarStruct time 8
WTSBarStruct open 16
WTSBarStruct vol 64
WTSBarStruct add 80
WTSTickStruct sizeof 512
WTSTickStruct price 48
WTSTickStruct trading_date 152
WTSTickStruct action_time 160
WTSTickStruct bid_prices 192
WTSTickStruct ask_qty 432
WTSTransStruct sizeof 112
WTSTransStruct index 64
WTSTransStruct volume 88
WTSTransStruct bidorder 104
WTSOrdDtlStruct sizeof 96
WTSOrdDtlStruct index 64
WTSOrdDtlStruct otype 88
WTSOrdQueStruct sizeof 280
WTSOrdQueStruct price 64
WTSOrdQueStruct volumes 80
`
	if err := VerifyAgainstProbeOutput(sample); err != nil {
		t.Fatalf("expected valid probe output, got error: %v", err)
	}
}

func TestVerifyAgainstProbeOutputDetectsMismatch(t *testing.T) {
	bad := `
WTSBarStruct sizeof 80
WTSBarStruct time 8
WTSBarStruct open 16
WTSBarStruct vol 64
WTSBarStruct add 80
WTSTickStruct sizeof 512
WTSTickStruct price 48
WTSTickStruct trading_date 152
WTSTickStruct action_time 160
WTSTickStruct bid_prices 192
WTSTickStruct ask_qty 432
WTSTransStruct sizeof 112
WTSTransStruct index 64
WTSTransStruct volume 88
WTSTransStruct bidorder 104
WTSOrdDtlStruct sizeof 96
WTSOrdDtlStruct index 64
WTSOrdDtlStruct otype 88
WTSOrdQueStruct sizeof 280
WTSOrdQueStruct price 64
WTSOrdQueStruct volumes 80
`
	if err := VerifyAgainstProbeOutput(bad); err == nil {
		t.Fatal("expected mismatch error for WTSBarStruct sizeof 80")
	}
}

func TestVerifyAgainstProbeOutputDetectsMissingEntry(t *testing.T) {
	missing := `
WTSBarStruct sizeof 88
WTSBarStruct time 8
`
	if err := VerifyAgainstProbeOutput(missing); err == nil {
		t.Fatal("expected error for missing probe entries")
	}
}
