package datahelper

import (
	"encoding/csv"
	"fmt"
	"math"
	"os"
	"strconv"
	"strings"

	"wondertrader/wtgo/internal/tools"
	"wondertrader/wtgo/pkg/cta"
)

// Provider abstracts historical bar/tick ingestion (equivalent to wtpy/apps/datahelper).
// External vendor services (Tushare/Baostock/RqData/TqSdk/MySQL) require external accounts
// and are not directly connected in offline CLI verification; use CSVProvider or MockProvider.
type Provider interface {
	Name() string
	FetchBars(code, period string, count int) ([]cta.Bar, error)
}

func isDailyPeriod(period string) bool {
	p := strings.ToLower(strings.TrimSpace(period))
	return len(p) > 0 && p[0] == 'd'
}

func toWTMinuteRawTime(date uint32, rawTime uint64) uint64 {
	if date < 19900000 {
		return rawTime
	}
	if rawTime >= 199000000000 {
		return rawTime - 199000000000
	}
	if rawTime >= 10000 {
		// Already in WT offset format (date-19900000)*10000 + HHMM
		return rawTime
	}
	hhmm := rawTime
	if hhmm == 0 {
		hhmm = 1500
	}
	return uint64(date-19900000)*10000 + hhmm
}

// CSVProvider reads OHLCV bars from a local CSV file with header:
// date,time,open,high,low,close,volume (time optional for daily bars).
type CSVProvider struct {
	Path string
}

func (p CSVProvider) Name() string { return "csv" }

func (p CSVProvider) FetchBars(code, period string, count int) ([]cta.Bar, error) {
	_ = code
	f, err := os.Open(p.Path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	rows, err := csv.NewReader(f).ReadAll()
	if err != nil {
		return nil, err
	}
	if len(rows) < 2 {
		return nil, fmt.Errorf("csv %s contains no data rows", p.Path)
	}
	if len(rows[0]) > 0 {
		rows[0][0] = strings.TrimPrefix(rows[0][0], "\uFEFF")
	}
	col := make(map[string]int, len(rows[0]))
	for i, h := range rows[0] {
		col[strings.TrimSpace(strings.ToLower(h))] = i
	}
	if _, ok := col["date"]; !ok {
		return nil, fmt.Errorf("csv %s missing required column \"date\"", p.Path)
	}
	if _, ok := col["close"]; !ok {
		return nil, fmt.Errorf("csv %s missing required column \"close\"", p.Path)
	}
	parseFloatCell := func(row []string, rowNum int, name string, required bool) (float64, error) {
		i, ok := col[name]
		if !ok || i >= len(row) {
			if required {
				return 0, fmt.Errorf("csv %s row %d missing %q", p.Path, rowNum, name)
			}
			return 0, nil
		}
		raw := strings.TrimSpace(row[i])
		if raw == "" {
			if required {
				return 0, fmt.Errorf("csv %s row %d empty %q", p.Path, rowNum, name)
			}
			return 0, nil
		}
		v, err := strconv.ParseFloat(raw, 64)
		if err != nil || math.IsNaN(v) || math.IsInf(v, 0) {
			return 0, fmt.Errorf("csv %s row %d invalid %q value %q", p.Path, rowNum, name, raw)
		}
		return v, nil
	}
	parseUintCell := func(row []string, rowNum int, name string, required bool) (uint64, error) {
		i, ok := col[name]
		if !ok || i >= len(row) {
			if required {
				return 0, fmt.Errorf("csv %s row %d missing %q", p.Path, rowNum, name)
			}
			return 0, nil
		}
		raw := strings.TrimSpace(row[i])
		if raw == "" {
			if required {
				return 0, fmt.Errorf("csv %s row %d empty %q", p.Path, rowNum, name)
			}
			return 0, nil
		}
		v, err := strconv.ParseUint(raw, 10, 64)
		if err != nil {
			return 0, fmt.Errorf("csv %s row %d invalid %q value %q", p.Path, rowNum, name, raw)
		}
		return v, nil
	}

	out := make([]cta.Bar, 0, len(rows)-1)
	daily := isDailyPeriod(period)
	for idx, r := range rows[1:] {
		rowNum := idx + 2
		d64, err := parseUintCell(r, rowNum, "date", true)
		if err != nil {
			return nil, err
		}
		if d64 == 0 || d64 > math.MaxUint32 {
			return nil, fmt.Errorf("csv %s row %d invalid date %d", p.Path, rowNum, d64)
		}
		d := uint32(d64)
		rt, err := parseUintCell(r, rowNum, "time", false)
		if err != nil {
			return nil, err
		}
		if daily {
			rt = 0
		} else {
			rt = toWTMinuteRawTime(d, rt)
		}
		c, err := parseFloatCell(r, rowNum, "close", true)
		if err != nil {
			return nil, err
		}
		o, err := parseFloatCell(r, rowNum, "open", false)
		if err != nil {
			return nil, err
		}
		h, err := parseFloatCell(r, rowNum, "high", false)
		if err != nil {
			return nil, err
		}
		l, err := parseFloatCell(r, rowNum, "low", false)
		if err != nil {
			return nil, err
		}
		v, err := parseFloatCell(r, rowNum, "volume", false)
		if err != nil {
			return nil, err
		}
		out = append(out, cta.Bar{
			Date: d, RawTime: rt, CloseTime: cta.BarCloseTime(period, d, rt),
			Open: o, High: h, Low: l, Close: c, Settle: c, Volume: v, Money: v * c,
		})
	}
	if count > 0 && len(out) > count {
		out = out[len(out)-count:]
	}
	return out, nil
}

// MockProvider generates deterministic synthetic OHLCV bars for offline testing.
type MockProvider struct {
	StartDate uint32
	BasePrice float64
}

func (m MockProvider) Name() string { return "mock" }

func (m MockProvider) FetchBars(code, period string, count int) ([]cta.Bar, error) {
	_ = code
	if count <= 0 {
		count = 20
	}
	start := m.StartDate
	if start == 0 {
		start = 20240102
	}
	base := m.BasePrice
	if base <= 0 {
		base = 3.5
	}
	out := make([]cta.Bar, 0, count)
	y, mo, d := int(start/10000), int((start%10000)/100), int(start%100)
	daily := isDailyPeriod(period)
	stepMin := 1
	if !daily && len(period) > 1 {
		if n, err := strconv.Atoi(strings.TrimSpace(period[1:])); err == nil && n > 0 {
			stepMin = n
		}
	}
	curMin := 9*60 + 30 // 09:30
	for i := 0; i < count; i++ {
		ymd := uint32(y*10000 + mo*100 + d)
		p := base + 0.25*math.Sin(float64(i)*0.35)
		var rt uint64
		if !daily {
			curMin += stepMin
			if curMin > 11*60+30 && curMin < 13*60 {
				curMin = 13*60 + stepMin
			}
			if curMin > 15*60 {
				curMin = 9*60 + 30 + stepMin
				d++
				if d > 28 {
					d = 1
					mo++
					if mo > 12 {
						mo = 1
						y++
					}
				}
				ymd = uint32(y*10000 + mo*100 + d)
			}
			hhmm := uint64((curMin/60)*100 + (curMin % 60))
			rt = toWTMinuteRawTime(ymd, hhmm)
		}
		out = append(out, cta.Bar{
			Date: ymd, RawTime: rt, CloseTime: cta.BarCloseTime(period, ymd, rt),
			Open: p - 0.01, High: p + 0.03, Low: p - 0.03, Close: p, Settle: p,
			Volume: 100000, Money: 100000 * p,
		})
		if daily {
			d++
			if d > 28 {
				d = 1
				mo++
				if mo > 12 {
					mo = 1
					y++
				}
			}
		}
	}
	return out, nil
}

// ExportBarsToDSB writes bars fetched from provider into a WonderTrader .dsb file via WtDtHelper.
func ExportBarsToDSB(runtimeDir string, p Provider, code, period string, count int, outFile string) (int, error) {
	bars, err := p.FetchBars(code, period, count)
	if err != nil {
		return 0, err
	}
	wtPeriod := period
	if period == "d1" {
		wtPeriod = "d"
	}
	if err := tools.DtHelperStoreBars(runtimeDir, outFile, bars, wtPeriod); err != nil {
		return 0, err
	}
	return len(bars), nil
}
