package report

import (
	"encoding/csv"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

// Metrics captures key backtest performance statistics matching WtBtAnalyst semantics.
type Metrics struct {
	StrategyDir      string  `json:"strategy_dir"`
	InitialCapital   float64 `json:"initial_capital"`
	TradingDays      int     `json:"trading_days"`
	TotalReturn      float64 `json:"total_return"`
	TotalReturnPct   float64 `json:"total_return_pct"`
	AnnualizedReturn float64 `json:"annualized_return"`
	MaxDrawdown      float64 `json:"max_drawdown"`
	MaxDrawdownPct   float64 `json:"max_drawdown_pct"`
	Sharpe           float64 `json:"sharpe"`
	Sortino          float64 `json:"sortino"`
	TotalSignals     int     `json:"total_signals"`
	TotalTrades      int     `json:"total_trades"`
	ClosedTrades     int     `json:"closed_trades"`
	WinTrades        int     `json:"win_trades"`
	LossTrades       int     `json:"loss_trades"`
	WinRate          float64 `json:"win_rate"`
	GrossProfit      float64 `json:"gross_profit"`
	GrossLoss        float64 `json:"gross_loss"`
	ProfitFactor     float64 `json:"profit_factor"`
	TotalPnL         float64 `json:"total_pnl"`
	AvgPnL           float64 `json:"avg_pnl"`
	TotalFees        float64 `json:"total_fees"`
}

func readCSV(path string) ([]string, [][]string, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, nil, err
	}
	defer f.Close()
	r := csv.NewReader(f)
	r.FieldsPerRecord = -1
	rows, err := r.ReadAll()
	if err != nil {
		return nil, nil, err
	}
	if len(rows) == 0 {
		return nil, nil, nil
	}
	hdr := make([]string, len(rows[0]))
	for i, h := range rows[0] {
		hdr[i] = strings.TrimSpace(strings.ToLower(h))
	}
	return hdr, rows[1:], nil
}

func colIndex(hdr []string, name string) int {
	for i, h := range hdr {
		if h == name {
			return i
		}
	}
	return -1
}

func parseFloat(row []string, idx int) float64 {
	if idx < 0 || idx >= len(row) {
		return 0
	}
	v, _ := strconv.ParseFloat(strings.TrimSpace(row[idx]), 64)
	return v
}

// Analyze evaluates a WonderTrader strategy output directory containing
// funds.csv, closes.csv, trades.csv, and signals.csv.
func Analyze(strategyDir string, initialCapital float64) (Metrics, error) {
	if initialCapital <= 0 {
		initialCapital = 100000.0
	}
	m := Metrics{
		StrategyDir:    strategyDir,
		InitialCapital: initialCapital,
	}

	// signals.csv
	if _, rows, err := readCSV(filepath.Join(strategyDir, "signals.csv")); err == nil {
		m.TotalSignals = len(rows)
	}

	// trades.csv
	if hdr, rows, err := readCSV(filepath.Join(strategyDir, "trades.csv")); err == nil {
		m.TotalTrades = len(rows)
		feeIdx := colIndex(hdr, "fee")
		for _, r := range rows {
			m.TotalFees += parseFloat(r, feeIdx)
		}
	}

	// closes.csv
	if hdr, rows, err := readCSV(filepath.Join(strategyDir, "closes.csv")); err == nil {
		pnlIdx := colIndex(hdr, "profit")
		if pnlIdx < 0 {
			pnlIdx = colIndex(hdr, "pnl")
		}
		for _, r := range rows {
			pnl := parseFloat(r, pnlIdx)
			m.ClosedTrades++
			m.TotalPnL += pnl
			if pnl > 0 {
				m.WinTrades++
				m.GrossProfit += pnl
			} else if pnl < 0 {
				m.LossTrades++
				m.GrossLoss += -pnl
			}
		}
		if m.ClosedTrades > 0 {
			m.WinRate = float64(m.WinTrades) / float64(m.ClosedTrades)
			m.AvgPnL = m.TotalPnL / float64(m.ClosedTrades)
		}
		if m.GrossLoss > 0 {
			m.ProfitFactor = m.GrossProfit / m.GrossLoss
		} else if m.GrossProfit > 0 {
			m.ProfitFactor = math.Inf(1)
		}
	}

	// funds.csv: WonderTrader dynbalance already equals closeprofit + positionprofit - fee.
	if hdr, rows, err := readCSV(filepath.Join(strategyDir, "funds.csv")); err == nil && len(rows) > 0 {
		dynIdx := colIndex(hdr, "dynbalance")
		equities := make([]float64, 0, len(rows))
		for _, r := range rows {
			db := parseFloat(r, dynIdx)
			eq := initialCapital + db
			equities = append(equities, eq)
		}
		m.TradingDays = len(equities)
		finalEq := equities[len(equities)-1]
		m.TotalReturn = finalEq - initialCapital
		m.TotalReturnPct = m.TotalReturn / initialCapital * 100.0
		if m.TradingDays > 0 && finalEq > 0 {
			m.AnnualizedReturn = math.Pow(finalEq/initialCapital, 250.0/float64(m.TradingDays)) - 1.0
		}

		peak := initialCapital
		for _, eq := range equities {
			if eq > peak {
				peak = eq
			}
			dd := peak - eq
			if dd > m.MaxDrawdown {
				m.MaxDrawdown = dd
			}
			if peak > 0 {
				ddPct := dd / peak * 100.0
				if ddPct > m.MaxDrawdownPct {
					m.MaxDrawdownPct = ddPct
				}
			}
		}

		if len(equities) > 1 {
			rets := make([]float64, 0, len(equities)-1)
			prev := initialCapital
			for _, eq := range equities {
				if prev > 0 {
					rets = append(rets, (eq-prev)/prev)
				}
				prev = eq
			}
			if len(rets) > 1 {
				mean := 0.0
				for _, r := range rets {
					mean += r
				}
				mean /= float64(len(rets))
				varSum := 0.0
				downSum := 0.0
				downN := 0
				for _, r := range rets {
					d := r - mean
					varSum += d * d
					if r < 0 {
						downSum += r * r
						downN++
					}
				}
				std := math.Sqrt(varSum / float64(len(rets)-1))
				if std > 0 {
					m.Sharpe = mean / std * math.Sqrt(250.0)
				}
				if downN > 0 {
					downDev := math.Sqrt(downSum / float64(len(rets)))
					if downDev > 0 {
						m.Sortino = mean / downDev * math.Sqrt(250.0)
					}
				}
			}
		}
	}

	return m, nil
}

func sanitizeFloat(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	return v
}

func sanitizeMetrics(m Metrics) Metrics {
	m.InitialCapital = sanitizeFloat(m.InitialCapital)
	m.TotalReturn = sanitizeFloat(m.TotalReturn)
	m.TotalReturnPct = sanitizeFloat(m.TotalReturnPct)
	m.AnnualizedReturn = sanitizeFloat(m.AnnualizedReturn)
	m.MaxDrawdown = sanitizeFloat(m.MaxDrawdown)
	m.MaxDrawdownPct = sanitizeFloat(m.MaxDrawdownPct)
	m.Sharpe = sanitizeFloat(m.Sharpe)
	m.Sortino = sanitizeFloat(m.Sortino)
	m.WinRate = sanitizeFloat(m.WinRate)
	m.GrossProfit = sanitizeFloat(m.GrossProfit)
	m.GrossLoss = sanitizeFloat(m.GrossLoss)
	m.ProfitFactor = sanitizeFloat(m.ProfitFactor)
	m.TotalPnL = sanitizeFloat(m.TotalPnL)
	m.AvgPnL = sanitizeFloat(m.AvgPnL)
	m.TotalFees = sanitizeFloat(m.TotalFees)
	return m
}

// WriteReport writes report.json and report.md into outDir.
func WriteReport(m Metrics, outDir string) (jsonPath, mdPath string, err error) {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", "", err
	}
	jsonPath = filepath.Join(outDir, "report.json")
	mdPath = filepath.Join(outDir, "report.md")

	safe := sanitizeMetrics(m)
	raw, err := json.MarshalIndent(safe, "", "  ")
	if err != nil {
		return "", "", err
	}
	if err := os.WriteFile(jsonPath, raw, 0o644); err != nil {
		return "", "", err
	}

	pfStr := fmt.Sprintf("%.4f", m.ProfitFactor)
	if math.IsInf(m.ProfitFactor, 1) {
		pfStr = "inf"
	}
	md := fmt.Sprintf(`# Backtest Analytics Report

- **Strategy Dir**: %s
- **Initial Capital**: %.2f
- **Trading Days**: %d

| Metric | Value |
|---|---|
| Total Return | %.2f (%.4f%%) |
| Annualized Return | %.4f%% |
| Max Drawdown | %.2f (%.4f%%) |
| Sharpe Ratio | %.4f |
| Sortino Ratio | %.4f |
| Total Signals | %d |
| Total Trades | %d |
| Closed Trades | %d |
| Win / Loss | %d / %d (Win Rate: %.2f%%) |
| Profit Factor | %s |
| Total P/L | %.2f |
| Avg P/L | %.2f |
| Total Fees | %.2f |
`, m.StrategyDir, m.InitialCapital, m.TradingDays,
		m.TotalReturn, m.TotalReturnPct,
		m.AnnualizedReturn*100.0,
		m.MaxDrawdown, m.MaxDrawdownPct,
		m.Sharpe, m.Sortino,
		m.TotalSignals, m.TotalTrades, m.ClosedTrades,
		m.WinTrades, m.LossTrades, m.WinRate*100.0,
		pfStr, m.TotalPnL, m.AvgPnL, m.TotalFees)

	if err := os.WriteFile(mdPath, []byte(md), 0o644); err != nil {
		return "", "", err
	}
	return jsonPath, mdPath, nil
}
