package optimizer

import (
	"encoding/csv"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"sync"

	"wondertrader/wtgo/internal/report"
)

// CandidateResult captures one evaluated parameter point.
type CandidateResult struct {
	Index  int                    `json:"index"`
	Params map[string]interface{} `json:"params"`
	Score  float64                `json:"score"`
	Metric string                 `json:"metric"`
	Report report.Metrics         `json:"report"`
	OutDir string                 `json:"out_dir"`
	Error  string                 `json:"error,omitempty"`
}

// GridSpec defines a parallel grid search over a base run_spec JSON template.
type GridSpec struct {
	GoBin      string                   `json:"go_bin"`
	RuntimeDir string                   `json:"runtime_dir"`
	Mode       string                   `json:"mode"`   // "cta" (default) or "hft"
	Metric     string                   `json:"metric"` // "sharpe", "total_return", "profit_factor"
	Capital    float64                  `json:"capital"`
	Workers    int                      `json:"workers"`
	OutDir     string                   `json:"out_dir"`
	BaseSpec   map[string]interface{}   `json:"base_spec"`
	Grid       map[string][]interface{} `json:"grid"`
}

// Evaluator runs a single parameter set and returns its score and report.
type Evaluator func(index int, params map[string]interface{}, outDir string) (CandidateResult, error)

// ExpandGrid produces the Cartesian product of grid parameter values in deterministic key order.
func ExpandGrid(grid map[string][]interface{}) []map[string]interface{} {
	keys := make([]string, 0, len(grid))
	for k, vals := range grid {
		if len(vals) > 0 {
			keys = append(keys, k)
		}
	}
	sort.Strings(keys)
	if len(keys) == 0 {
		return []map[string]interface{}{{}}
	}
	out := []map[string]interface{}{{}}
	for _, k := range keys {
		vals := grid[k]
		next := make([]map[string]interface{}, 0, len(out)*len(vals))
		for _, base := range out {
			for _, v := range vals {
				cp := make(map[string]interface{}, len(base)+1)
				for bk, bv := range base {
					cp[bk] = bv
				}
				cp[k] = v
				next = append(next, cp)
			}
		}
		out = next
	}
	return out
}

func extractMetric(m report.Metrics, metric string) float64 {
	switch metric {
	case "total_return", "return":
		return m.TotalReturn
	case "profit_factor", "pf":
		return m.ProfitFactor
	default:
		return m.Sharpe
	}
}

// DefaultSubprocessEvaluator spawns an isolated wt-go-cta process per candidate.
func DefaultSubprocessEvaluator(goBin, runtimeDir, mode, metric string, capital float64, baseSpec map[string]interface{}) Evaluator {
	if mode == "" {
		mode = "cta"
	}
	if metric == "" {
		metric = "sharpe"
	}
	if capital <= 0 {
		capital = 100000.0
	}
	subCmd := "backtest"
	if mode == "hft" {
		subCmd = "hft-backtest"
	}
	return func(idx int, params map[string]interface{}, outDir string) (CandidateResult, error) {
		res := CandidateResult{Index: idx, Params: params, Metric: metric, OutDir: outDir}
		if err := os.MkdirAll(outDir, 0o755); err != nil {
			res.Error = err.Error()
			return res, err
		}
		merged := make(map[string]interface{}, len(baseSpec)+len(params))
		for k, v := range baseSpec {
			merged[k] = v
		}
		for k, v := range params {
			merged[k] = v
		}
		straName, _ := merged["strategy_name"].(string)
		if straName == "" {
			straName = fmt.Sprintf("opt_%d", idx)
			merged["strategy_name"] = straName
		}
		specPath := filepath.Join(outDir, "spec.json")
		raw, err := json.MarshalIndent(merged, "", "  ")
		if err != nil {
			res.Error = err.Error()
			return res, err
		}
		if err := os.WriteFile(specPath, raw, 0o644); err != nil {
			res.Error = err.Error()
			return res, err
		}
		cmd := exec.Command(goBin, subCmd, "--runtime", runtimeDir, "--config", specPath, "--out", outDir)
		if runtime.GOOS == "windows" {
			cmd.Env = append(os.Environ(), "PATH="+runtimeDir+";"+os.Getenv("PATH"))
		} else {
			cmd.Env = append(os.Environ(), "LD_LIBRARY_PATH="+runtimeDir+":"+os.Getenv("LD_LIBRARY_PATH"))
		}
		if out, rerr := cmd.CombinedOutput(); rerr != nil {
			res.Error = fmt.Sprintf("%v: %s", rerr, string(out))
			return res, nil
		}
		m, aerr := report.Analyze(filepath.Join(outDir, straName), capital)
		if aerr != nil {
			res.Error = aerr.Error()
			return res, nil
		}
		res.Report = m
		res.Score = extractMetric(m, metric)
		return res, nil
	}
}

// RunGrid executes all grid candidates with bounded parallelism and writes summary.json + summary.csv.
func RunGrid(spec GridSpec, eval Evaluator) ([]CandidateResult, error) {
	if spec.OutDir == "" {
		return nil, fmt.Errorf("empty OutDir")
	}
	if err := os.MkdirAll(spec.OutDir, 0o755); err != nil {
		return nil, err
	}
	if eval == nil {
		eval = DefaultSubprocessEvaluator(spec.GoBin, spec.RuntimeDir, spec.Mode, spec.Metric, spec.Capital, spec.BaseSpec)
	}
	combos := ExpandGrid(spec.Grid)
	workers := spec.Workers
	if workers <= 0 {
		workers = 2
	}
	if workers > len(combos) {
		workers = len(combos)
	}

	results := make([]CandidateResult, len(combos))
	jobs := make(chan int, len(combos))
	for i := range combos {
		jobs <- i
	}
	close(jobs)

	var wg sync.WaitGroup
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for idx := range jobs {
				candDir := filepath.Join(spec.OutDir, fmt.Sprintf("cand_%04d", idx))
				r, err := eval(idx, combos[idx], candDir)
				if err != nil && r.Error == "" {
					r.Error = err.Error()
				}
				results[idx] = r
			}
		}()
	}
	wg.Wait()

	sortCandidates(results)

	if err := writeSummary(spec.OutDir, "summary", results); err != nil {
		return results, err
	}
	return results, nil
}

func sanitizeFloat(v float64) float64 {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	return v
}

func sanitizeCandidate(r CandidateResult) CandidateResult {
	r.Score = sanitizeFloat(r.Score)
	r.Report.InitialCapital = sanitizeFloat(r.Report.InitialCapital)
	r.Report.TotalReturn = sanitizeFloat(r.Report.TotalReturn)
	r.Report.TotalReturnPct = sanitizeFloat(r.Report.TotalReturnPct)
	r.Report.AnnualizedReturn = sanitizeFloat(r.Report.AnnualizedReturn)
	r.Report.MaxDrawdown = sanitizeFloat(r.Report.MaxDrawdown)
	r.Report.MaxDrawdownPct = sanitizeFloat(r.Report.MaxDrawdownPct)
	r.Report.Sharpe = sanitizeFloat(r.Report.Sharpe)
	r.Report.Sortino = sanitizeFloat(r.Report.Sortino)
	r.Report.WinRate = sanitizeFloat(r.Report.WinRate)
	r.Report.GrossProfit = sanitizeFloat(r.Report.GrossProfit)
	r.Report.GrossLoss = sanitizeFloat(r.Report.GrossLoss)
	r.Report.ProfitFactor = sanitizeFloat(r.Report.ProfitFactor)
	r.Report.TotalPnL = sanitizeFloat(r.Report.TotalPnL)
	r.Report.AvgPnL = sanitizeFloat(r.Report.AvgPnL)
	r.Report.TotalFees = sanitizeFloat(r.Report.TotalFees)
	return r
}

func sortCandidates(results []CandidateResult) {
	sort.SliceStable(results, func(i, j int) bool {
		okI := results[i].Error == "" && !math.IsNaN(results[i].Score)
		okJ := results[j].Error == "" && !math.IsNaN(results[j].Score)
		if okI != okJ {
			return okI
		}
		if !okI {
			return false
		}
		return results[i].Score > results[j].Score
	})
}

func writeSummary(outDir, prefix string, results []CandidateResult) error {
	safe := make([]CandidateResult, len(results))
	for i, r := range results {
		safe[i] = sanitizeCandidate(r)
	}
	raw, err := json.MarshalIndent(safe, "", "  ")
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(outDir, prefix+".json"), raw, 0o644); err != nil {
		return err
	}
	f, err := os.Create(filepath.Join(outDir, prefix+".csv"))
	if err != nil {
		return err
	}
	defer f.Close()
	w := csv.NewWriter(f)
	_ = w.Write([]string{"rank", "index", "metric", "score", "trades", "return", "max_dd_pct", "sharpe", "params", "error"})
	for rank, r := range safe {
		pj, _ := json.Marshal(r.Params)
		_ = w.Write([]string{
			strconv.Itoa(rank + 1),
			strconv.Itoa(r.Index),
			r.Metric,
			fmt.Sprintf("%.6f", r.Score),
			strconv.Itoa(r.Report.TotalTrades),
			fmt.Sprintf("%.4f", r.Report.TotalReturn),
			fmt.Sprintf("%.4f", r.Report.MaxDrawdownPct),
			fmt.Sprintf("%.6f", r.Report.Sharpe),
			string(pj),
			r.Error,
		})
	}
	w.Flush()
	return w.Error()
}
