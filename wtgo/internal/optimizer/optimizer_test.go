package optimizer

import (
	"errors"
	"math"
	"os"
	"path/filepath"
	"testing"

	"wondertrader/wtgo/internal/report"
)

func TestExpandGridAndRunGridRanking(t *testing.T) {
	grid := map[string][]interface{}{
		"days": {3, 5, 10},
		"lot":  {100, 200},
	}
	combos := ExpandGrid(grid)
	if len(combos) != 6 {
		t.Fatalf("expected 6 combos, got %d", len(combos))
	}
	outDir := t.TempDir()
	res, err := RunGrid(GridSpec{
		OutDir:  outDir,
		Workers: 2,
		Grid:    grid,
	}, func(idx int, params map[string]interface{}, _ string) (CandidateResult, error) {
		d := float64(params["days"].(int))
		l := float64(params["lot"].(int))
		return CandidateResult{Index: idx, Params: params, Metric: "sharpe", Score: d*10 + l/100}, nil
	})
	if err != nil {
		t.Fatalf("RunGrid failed: %v", err)
	}
	if res[0].Params["days"].(int) != 10 || res[0].Params["lot"].(int) != 200 {
		t.Fatalf("expected best candidate days=10 lot=200, got %+v", res[0])
	}
	for _, fn := range []string{"summary.json", "summary.csv"} {
		if info, serr := os.Stat(filepath.Join(outDir, fn)); serr != nil || info.Size() == 0 {
			t.Fatalf("expected non-empty %s", fn)
		}
	}
}

func TestRunGAConvergesDeterministically(t *testing.T) {
	outDir := t.TempDir()
	res, err := RunGA(GASpec{
		OutDir:       outDir,
		Population:   8,
		Generations:  5,
		Elite:        2,
		MutationRate: 0.3,
		Seed:         42,
		Workers:      2,
		Bounds: []ParamBound{
			{Name: "x", Min: 0, Max: 10, IsInt: true},
		},
	}, func(idx int, params map[string]interface{}, _ string) (CandidateResult, error) {
		x := float64(params["x"].(int))
		score := -math.Abs(x - 7.0)
		return CandidateResult{Index: idx, Params: params, Metric: "score", Score: score}, nil
	})
	if err != nil {
		t.Fatalf("RunGA failed: %v", err)
	}
	if len(res) != 40 {
		t.Fatalf("expected 40 evaluations, got %d", len(res))
	}
	if res[0].Score < -1.0 {
		t.Fatalf("expected GA to get close to x=7 (score>=-1), got %+v", res[0])
	}
	if _, serr := os.Stat(filepath.Join(outDir, "ga_summary.json")); serr != nil {
		t.Fatal(serr)
	}
}

func TestOptimizerInfSanitizationAndEvalErrorHandling(t *testing.T) {
	outDir := t.TempDir()
	res, err := RunGrid(GridSpec{
		OutDir:  outDir,
		Workers: 2,
		Grid:    map[string][]interface{}{"x": {1, 2, 3}},
	}, func(idx int, params map[string]interface{}, _ string) (CandidateResult, error) {
		x := params["x"].(int)
		if x == 3 {
			return CandidateResult{Index: idx, Params: params, Metric: "pf", Score: 999}, errors.New("eval failed")
		}
		if x == 2 {
			return CandidateResult{
				Index: idx, Params: params, Metric: "pf", Score: math.Inf(1),
				Report: report.Metrics{ProfitFactor: math.Inf(1), Sharpe: math.NaN()},
			}, nil
		}
		return CandidateResult{Index: idx, Params: params, Metric: "pf", Score: 1.5}, nil
	})
	if err != nil {
		t.Fatalf("RunGrid with +Inf/NaN and eval error failed: %v", err)
	}
	if res[0].Error != "" || res[0].Params["x"].(int) != 2 {
		t.Fatalf("expected x=2 (+Inf valid) ranked first, got %+v", res)
	}
	if res[len(res)-1].Error == "" || res[len(res)-1].Params["x"].(int) != 3 {
		t.Fatalf("expected failed candidate x=3 ranked last with Error recorded, got %+v", res)
	}

	gaOut := t.TempDir()
	gaRes, err := RunGA(GASpec{
		OutDir:      gaOut,
		Population:  4,
		Generations: 2,
		Elite:       1,
		Seed:        7,
		Workers:     2,
		Bounds:      []ParamBound{{Name: "x", Min: 0, Max: 10, IsInt: true}},
	}, func(idx int, params map[string]interface{}, _ string) (CandidateResult, error) {
		x := params["x"].(int)
		if x%2 == 0 {
			return CandidateResult{Index: idx, Params: params, Metric: "pf", Score: 100}, errors.New("even fails")
		}
		return CandidateResult{
			Index: idx, Params: params, Metric: "pf", Score: math.Inf(1),
			Report: report.Metrics{ProfitFactor: math.Inf(1)},
		}, nil
	})
	if err != nil {
		t.Fatalf("RunGA with +Inf and eval error failed: %v", err)
	}
	if len(gaRes) == 0 || gaRes[0].Error != "" {
		t.Fatalf("expected valid candidate ranked first in GA, got %+v", gaRes)
	}
}
