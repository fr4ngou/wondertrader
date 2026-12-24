package report

import (
	"math"
	"os"
	"path/filepath"
	"testing"
)

func TestAnalyzeAndWriteReport(t *testing.T) {
	dir := t.TempDir()
	write := func(name, content string) {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("signals.csv", "code,target,sigprice,gentime,usertag\nA,1,10,202401021500,t1\nA,0,12,202401031500,t2\n")
	write("trades.csv", "code,time,direct,action,price,qty,tag,fee,barno\nA,202401021500,LONG,OPEN,10,1,t1,1.5,1\nA,202401031500,LONG,CLOSE,12,1,t2,1.5,2\n")
	write("closes.csv", "code,direct,opentime,openprice,closetime,closeprice,qty,profit,totalprofit,entertag,exittag,openbarno,closebarno\nA,LONG,202401021500,10,202401031500,12,1,200,200,t1,t2,1,2\nA,LONG,202401041500,12,202401051500,11,1,-100,100,t3,t4,3,4\n")
	write("funds.csv", "date,closeprofit,positionprofit,dynbalance,fee\n20240102,0,50,48.5,1.5\n20240103,200,0,197.0,3.0\n20240104,200,-150,45.5,4.5\n20240105,100,0,94.0,6.0\n")

	m, err := Analyze(dir, 10000)
	if err != nil {
		t.Fatalf("Analyze failed: %v", err)
	}
	if math.Abs(m.TotalReturn-94.0) > 1e-9 {
		t.Fatalf("expected TotalReturn=94.0 (dynbalance without double-counting closeprofit/fee), got %+v", m)
	}
	if m.TotalSignals != 2 || m.TotalTrades != 2 || m.ClosedTrades != 2 {
		t.Fatalf("unexpected counts: %+v", m)
	}
	if math.Abs(m.WinRate-0.5) > 1e-9 || math.Abs(m.ProfitFactor-2.0) > 1e-9 {
		t.Fatalf("unexpected winrate/pf: %+v", m)
	}
	if math.Abs(m.TotalFees-3.0) > 1e-9 || math.Abs(m.TotalPnL-100.0) > 1e-9 {
		t.Fatalf("unexpected fees/pnl: %+v", m)
	}
	if m.MaxDrawdown <= 0 || m.Sharpe == 0 {
		t.Fatalf("expected non-zero drawdown/sharpe: %+v", m)
	}

	jp, mp, err := WriteReport(m, filepath.Join(dir, "out"))
	if err != nil {
		t.Fatalf("WriteReport failed: %v", err)
	}
	for _, p := range []string{jp, mp} {
		info, serr := os.Stat(p)
		if serr != nil || info.Size() == 0 {
			t.Fatalf("expected non-empty %s, err=%v", p, serr)
		}
	}
}

func TestSortinoDenominatorAndWriteReportSanitizesNonFinite(t *testing.T) {
	dir := t.TempDir()
	// 4 returns: +0.01, -0.02, +0.01, +0.01 -> mean = 0.0025 (approx using exact ratios)
	// Using exact ratios: 10000 -> 10100 (+0.01) -> 9898 (-0.02) -> 9996.98 (+0.01) -> 10096.9498 (+0.01)
	funds := "date,closeprofit,positionprofit,dynbalance,fee\n" +
		"20240102,0,0,100.0,0\n" +
		"20240103,0,0,-102.0,0\n" +
		"20240104,0,0,-3.02,0\n" +
		"20240105,0,0,96.9498,0\n"
	if err := os.WriteFile(filepath.Join(dir, "funds.csv"), []byte(funds), 0o644); err != nil {
		t.Fatal(err)
	}
	m, err := Analyze(dir, 10000)
	if err != nil {
		t.Fatal(err)
	}
	// Expected downside dev = sqrt((-0.02)^2 / 4) = 0.01; mean = 0.0025; Sortino = 0.0025 / 0.01 * sqrt(250)
	wantSortino := (0.0025 / 0.01) * math.Sqrt(250.0)
	if math.Abs(m.Sortino-wantSortino) > 1e-6 {
		t.Fatalf("Sortino mismatch (denominator should be len(rets)=4): got %v want %v", m.Sortino, wantSortino)
	}

	// WriteReport must sanitize NaN/Inf in any float field without JSON marshal error.
	bad := m
	bad.AnnualizedReturn = math.Inf(1)
	bad.Sharpe = math.NaN()
	bad.Sortino = math.Inf(-1)
	bad.ProfitFactor = math.Inf(1)
	if _, _, err := WriteReport(bad, filepath.Join(dir, "sanitized")); err != nil {
		t.Fatalf("WriteReport should sanitize non-finite floats, got error: %v", err)
	}
}
