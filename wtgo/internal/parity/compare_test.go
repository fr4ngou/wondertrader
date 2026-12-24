package parity

import (
	"os"
	"path/filepath"
	"testing"
)

func writeFile(t *testing.T, dir, name, content string) {
	t.Helper()
	if err := os.WriteFile(filepath.Join(dir, name), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

func TestCompareDirsMatch(t *testing.T) {
	goDir := t.TempDir()
	pyDir := t.TempDir()

	writeFile(t, goDir, "signals.csv", "code,target,sigprice,gentime,usertag\nSSE.ETF.510300,100,3.500000,20240103150000000,ma\n")
	writeFile(t, pyDir, "signals.csv", "code,target,sigprice,gentime,usertag\nSSE.ETF.510300,100,3.5,20240103150000000,ma\n")
	writeFile(t, goDir, "trades.csv", "code,time,direct,action,price,qty,tag,fee,barno\nSSE.ETF.510300,202401041500,LONG,OPEN,3.6,100,ma,0.108,1\n")
	writeFile(t, pyDir, "trades.csv", "code,time,direct,action,price,qty,tag,fee,barno\nSSE.ETF.510300,202401041500,LONG,OPEN,3.6,100,ma,0.1080001,1\n")
	for _, f := range []string{"closes.csv", "positions.csv", "funds.csv"} {
		writeFile(t, goDir, f, "h\n")
		writeFile(t, pyDir, f, "h\n")
	}

	rep, err := CompareDirs(goDir, pyDir, 1e-6, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if !rep.Matched {
		t.Fatalf("expected match, got diffs: %v", rep.Diffs)
	}
}

func TestCompareDirsRejectsEmptyTradesAndDiff(t *testing.T) {
	goDir := t.TempDir()
	pyDir := t.TempDir()
	for _, f := range DefaultFiles {
		writeFile(t, goDir, f, "h\n")
		writeFile(t, pyDir, f, "h\n")
	}
	rep, err := CompareDirs(goDir, pyDir, 1e-6, true)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if rep.Matched {
		t.Fatal("expected mismatch when requireNonEmptyTrades=true and trades are empty")
	}
}
