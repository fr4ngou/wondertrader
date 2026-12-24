package parity

import (
	"encoding/csv"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
)

var DefaultFiles = []string{
	"signals.csv",
	"trades.csv",
	"closes.csv",
	"positions.csv",
	"funds.csv",
}

type FileSummary struct {
	File     string `json:"file"`
	GoRows   int    `json:"go_rows"`
	WtpyRows int    `json:"wtpy_rows"`
	Matched  bool   `json:"matched"`
}

type CompareReport struct {
	Matched bool          `json:"matched"`
	Files   []FileSummary `json:"files"`
	Diffs   []string      `json:"diffs,omitempty"`
}

// CompareDirs compares WT output CSVs between Go and wtpy runs row-by-row.
func CompareDirs(goDir, wtpyDir string, tol float64, requireNonEmptyTrades bool) (CompareReport, error) {
	if tol <= 0 {
		tol = 1e-6
	}
	report := CompareReport{Matched: true}

	for _, name := range DefaultFiles {
		goPath := filepath.Join(goDir, name)
		pyPath := filepath.Join(wtpyDir, name)

		goRows, err := readCSV(goPath)
		if err != nil {
			return report, fmt.Errorf("read %s: %w", goPath, err)
		}
		pyRows, err := readCSV(pyPath)
		if err != nil {
			return report, fmt.Errorf("read %s: %w", pyPath, err)
		}

		fs := FileSummary{
			File:     name,
			GoRows:   maxInt(0, len(goRows)-1),
			WtpyRows: maxInt(0, len(pyRows)-1),
			Matched:  true,
		}

		if requireNonEmptyTrades && (name == "signals.csv" || name == "trades.csv") {
			if fs.GoRows == 0 || fs.WtpyRows == 0 {
				fs.Matched = false
				report.Matched = false
				report.Diffs = append(report.Diffs, fmt.Sprintf("%s: expected non-empty rows, got go=%d wtpy=%d", name, fs.GoRows, fs.WtpyRows))
			}
		}

		if len(goRows) != len(pyRows) {
			fs.Matched = false
			report.Matched = false
			report.Diffs = append(report.Diffs, fmt.Sprintf("%s: row count mismatch go=%d wtpy=%d", name, len(goRows), len(pyRows)))
		} else {
			for r := 0; r < len(goRows); r++ {
				if len(goRows[r]) != len(pyRows[r]) {
					fs.Matched = false
					report.Matched = false
					report.Diffs = append(report.Diffs, fmt.Sprintf("%s row %d: col count mismatch go=%v wtpy=%v", name, r, goRows[r], pyRows[r]))
					continue
				}
				for c := 0; c < len(goRows[r]); c++ {
					gv := strings.TrimSpace(goRows[r][c])
					pv := strings.TrimSpace(pyRows[r][c])
					if gv == pv {
						continue
					}
					if r > 0 {
						gf, gerr := strconv.ParseFloat(gv, 64)
						pf, perr := strconv.ParseFloat(pv, 64)
						if gerr == nil && perr == nil && math.Abs(gf-pf) <= tol {
							continue
						}
					}
					fs.Matched = false
					report.Matched = false
					report.Diffs = append(report.Diffs, fmt.Sprintf("%s row %d col %d: go=%q wtpy=%q", name, r, c, gv, pv))
				}
			}
		}
		report.Files = append(report.Files, fs)
	}
	return report, nil
}

func readCSV(path string) ([][]string, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	r := csv.NewReader(f)
	r.FieldsPerRecord = -1
	return r.ReadAll()
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
