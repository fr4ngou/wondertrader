package wtdtservo

import (
	"os"
	"path/filepath"
	"testing"

	"wondertrader/wtgo/pkg/cta"
)

func TestStaticContextCopiesSlice(t *testing.T) {
	ctx := &StaticContext{
		Date: 20250101,
		Bars: map[string][]cta.Bar{
			"SSE.ETF.510300": {{Date: 20250101, Close: 4.0}},
		},
	}
	bars, err := ctx.GetBars("SSE.ETF.510300+", "d1", 10)
	if err != nil || len(bars) != 1 {
		t.Fatalf("GetBars failed: (%+v, %v)", bars, err)
	}
	bars[0].Close = 999.0
	if ctx.Bars["SSE.ETF.510300"][0].Close != 4.0 {
		t.Fatal("mutating returned slice modified StaticContext internal data")
	}
}

func TestLoadUniverseFromContracts(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "contracts.json")
	content := `{
		"SZSE": {
			"000001": {"product": "STK"},
			"159915": {"product": "ETF"},
			"BAD": {}
		},
		"SSE": {
			"600000": {"product": "STK"},
			"510300": {"product": "ETF"}
		}
	}`
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	got, err := LoadUniverseFromContracts(p)
	if err != nil {
		t.Fatalf("LoadUniverseFromContracts failed: %v", err)
	}
	want := []string{"SSE.ETF.510300", "SSE.STK.600000", "SZSE.ETF.159915", "SZSE.STK.000001"}
	if len(got) != len(want) {
		t.Fatalf("got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("got %v, want %v", got, want)
		}
	}
}
