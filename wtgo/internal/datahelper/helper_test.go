package datahelper

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCSVAndMockProviders(t *testing.T) {
	p := filepath.Join(t.TempDir(), "bars.csv")
	body := "date,time,open,high,low,close,volume\n20240102,0,3.5,3.6,3.4,3.55,1000\n20240103,0,3.55,3.7,3.5,3.65,1200\n"
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	bars, err := (CSVProvider{Path: p}).FetchBars("SSE.ETF.510300", "d1", 10)
	if err != nil || len(bars) != 2 || bars[1].Close != 3.65 {
		t.Fatalf("unexpected CSV bars: len=%d err=%v", len(bars), err)
	}

	mbars, err := (MockProvider{StartDate: 20240102, BasePrice: 4.0}).FetchBars("SSE.ETF.510300", "d1", 35)
	if err != nil || len(mbars) != 35 {
		t.Fatalf("unexpected mock bars: len=%d err=%v", len(mbars), err)
	}
	if mbars[34].Date <= mbars[0].Date {
		t.Fatalf("expected strictly increasing mock dates: %d -> %d", mbars[0].Date, mbars[34].Date)
	}

	// Minute bar timestamp conversion must produce WT (date-19900000)*10000 + HHMM format
	minCSV := filepath.Join(t.TempDir(), "min.csv")
	if err := os.WriteFile(minCSV, []byte("date,time,open,high,low,close,volume\n20240102,935,3.5,3.6,3.4,3.55,1000\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	cbars, err := (CSVProvider{Path: minCSV}).FetchBars("SSE.ETF.510300", "m5", 10)
	if err != nil || len(cbars) != 1 {
		t.Fatalf("unexpected minute CSV bars: len=%d err=%v", len(cbars), err)
	}
	wantRaw := uint64(20240102-19900000)*10000 + 935
	if cbars[0].RawTime != wantRaw || cbars[0].CloseTime != 202401020935 {
		t.Fatalf("unexpected minute CSV raw/close time: raw=%d (want %d) close=%d", cbars[0].RawTime, wantRaw, cbars[0].CloseTime)
	}
	mmBars, err := (MockProvider{StartDate: 20240102, BasePrice: 3.5}).FetchBars("SSE.ETF.510300", "m5", 5)
	if err != nil || len(mmBars) != 5 || mmBars[0].RawTime == 0 || mmBars[0].CloseTime < 202401020930 {
		t.Fatalf("unexpected minute mock bars: %+v err=%v", mmBars, err)
	}
}

func TestCSVProviderBOMRequiredColumnsAndStrictParsing(t *testing.T) {
	dir := t.TempDir()

	// 1. UTF-8 BOM on header[0] must be stripped cleanly.
	bomCSV := filepath.Join(dir, "bom.csv")
	if err := os.WriteFile(bomCSV, []byte("\uFEFFdate,open,high,low,close,volume\n20240102,3.5,3.6,3.4,3.55,1000\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	bars, err := (CSVProvider{Path: bomCSV}).FetchBars("SSE.ETF.510300", "d1", 10)
	if err != nil || len(bars) != 1 || bars[0].Date != 20240102 || bars[0].Close != 3.55 {
		t.Fatalf("expected BOM CSV to parse cleanly, got len=%d err=%v bars=%+v", len(bars), err, bars)
	}

	// 2. Missing required columns (date or close) must fail.
	noDate := filepath.Join(dir, "no_date.csv")
	_ = os.WriteFile(noDate, []byte("open,close\n3.5,3.6\n"), 0o644)
	if _, err := (CSVProvider{Path: noDate}).FetchBars("SSE.ETF.510300", "d1", 10); err == nil {
		t.Fatal("expected error when date column is missing")
	}
	noClose := filepath.Join(dir, "no_close.csv")
	_ = os.WriteFile(noClose, []byte("date,open\n20240102,3.5\n"), 0o644)
	if _, err := (CSVProvider{Path: noClose}).FetchBars("SSE.ETF.510300", "d1", 10); err == nil {
		t.Fatal("expected error when close column is missing")
	}

	// 3. Invalid date/time/OHLCV values must return explicit errors instead of 0.
	badDate := filepath.Join(dir, "bad_date.csv")
	_ = os.WriteFile(badDate, []byte("date,close\nnot_a_date,3.5\n"), 0o644)
	if _, err := (CSVProvider{Path: badDate}).FetchBars("SSE.ETF.510300", "d1", 10); err == nil {
		t.Fatal("expected parse error for invalid date")
	}
	badClose := filepath.Join(dir, "bad_close.csv")
	_ = os.WriteFile(badClose, []byte("date,close\n20240102,NaN\n"), 0o644)
	if _, err := (CSVProvider{Path: badClose}).FetchBars("SSE.ETF.510300", "d1", 10); err == nil {
		t.Fatal("expected parse error for NaN close")
	}
	badVol := filepath.Join(dir, "bad_vol.csv")
	_ = os.WriteFile(badVol, []byte("date,close,volume\n20240102,3.5,abc\n"), 0o644)
	if _, err := (CSVProvider{Path: badVol}).FetchBars("SSE.ETF.510300", "d1", 10); err == nil {
		t.Fatal("expected parse error for invalid volume")
	}
}
