package optimizer

import (
	"fmt"
	"math"
	"math/rand"
	"os"
	"path/filepath"
	"sync"
)

// ParamBound describes one tunable integer or float gene for genetic search.
type ParamBound struct {
	Name  string  `json:"name"`
	Min   float64 `json:"min"`
	Max   float64 `json:"max"`
	IsInt bool    `json:"is_int"`
}

// GASpec configures a genetic algorithm optimizer (WtCtaGAOptimizer equivalent).
type GASpec struct {
	GoBin        string                 `json:"go_bin"`
	RuntimeDir   string                 `json:"runtime_dir"`
	Mode         string                 `json:"mode"`
	Metric       string                 `json:"metric"`
	Capital      float64                `json:"capital"`
	Workers      int                    `json:"workers"`
	OutDir       string                 `json:"out_dir"`
	BaseSpec     map[string]interface{} `json:"base_spec"`
	Bounds       []ParamBound           `json:"bounds"`
	Population   int                    `json:"population"`
	Generations  int                    `json:"generations"`
	Elite        int                    `json:"elite"`
	MutationRate float64                `json:"mutation_rate"`
	Seed         int64                  `json:"seed"`
}

func sampleGene(rng *rand.Rand, b ParamBound) interface{} {
	v := b.Min + rng.Float64()*(b.Max-b.Min)
	if b.IsInt {
		n := int(v + 0.5)
		if float64(n) < b.Min {
			n = int(b.Min)
		}
		if float64(n) > b.Max {
			n = int(b.Max)
		}
		return n
	}
	return v
}

// RunGA runs a deterministic elitist genetic algorithm over ParamBound genes.
func RunGA(spec GASpec, eval Evaluator) ([]CandidateResult, error) {
	if spec.OutDir == "" {
		return nil, fmt.Errorf("empty OutDir")
	}
	if len(spec.Bounds) == 0 {
		return nil, fmt.Errorf("empty Bounds")
	}
	if err := os.MkdirAll(spec.OutDir, 0o755); err != nil {
		return nil, err
	}
	if eval == nil {
		eval = DefaultSubprocessEvaluator(spec.GoBin, spec.RuntimeDir, spec.Mode, spec.Metric, spec.Capital, spec.BaseSpec)
	}
	popSize := spec.Population
	if popSize < 2 {
		popSize = 4
	}
	gens := spec.Generations
	if gens < 1 {
		gens = 2
	}
	elite := spec.Elite
	if elite < 1 {
		elite = 1
	}
	if elite > popSize {
		elite = popSize
	}
	mutRate := spec.MutationRate
	if mutRate <= 0 {
		mutRate = 0.25
	}
	workers := spec.Workers
	if workers <= 0 {
		workers = 2
	}

	rng := rand.New(rand.NewSource(spec.Seed))
	pop := make([]map[string]interface{}, popSize)
	for i := 0; i < popSize; i++ {
		ind := make(map[string]interface{}, len(spec.Bounds))
		for _, b := range spec.Bounds {
			ind[b.Name] = sampleGene(rng, b)
		}
		pop[i] = ind
	}

	var allResults []CandidateResult
	idxSeq := 0
	for g := 0; g < gens; g++ {
		genRes := make([]CandidateResult, len(pop))
		jobs := make(chan int, len(pop))
		for i := range pop {
			jobs <- i
		}
		close(jobs)
		wCount := workers
		if wCount > len(pop) {
			wCount = len(pop)
		}
		var wg sync.WaitGroup
		for w := 0; w < wCount; w++ {
			wg.Add(1)
			go func() {
				defer wg.Done()
				for i := range jobs {
					id := idxSeq + i
					candDir := filepath.Join(spec.OutDir, fmt.Sprintf("gen%02d_ind%03d", g, i))
					r, err := eval(id, pop[i], candDir)
					if err != nil && r.Error == "" {
						r.Error = err.Error()
					}
					genRes[i] = r
				}
			}()
		}
		wg.Wait()
		idxSeq += len(pop)

		sortCandidates(genRes)
		allResults = append(allResults, genRes...)

		if g == gens-1 {
			break
		}
		valid := make([]CandidateResult, 0, len(genRes))
		for _, r := range genRes {
			if r.Error == "" && !math.IsNaN(r.Score) {
				valid = append(valid, r)
			}
		}
		next := make([]map[string]interface{}, 0, popSize)
		if len(valid) == 0 {
			for len(next) < popSize {
				ind := make(map[string]interface{}, len(spec.Bounds))
				for _, b := range spec.Bounds {
					ind[b.Name] = sampleGene(rng, b)
				}
				next = append(next, ind)
			}
			pop = next
			continue
		}
		eliteCnt := elite
		if eliteCnt > len(valid) {
			eliteCnt = len(valid)
		}
		for i := 0; i < eliteCnt; i++ {
			cp := make(map[string]interface{}, len(valid[i].Params))
			for k, v := range valid[i].Params {
				cp[k] = v
			}
			next = append(next, cp)
		}
		pool := eliteCnt
		if pool < 2 && len(valid) >= 2 {
			pool = 2
		}
		for len(next) < popSize {
			p1 := valid[rng.Intn(pool)].Params
			p2 := valid[rng.Intn(pool)].Params
			child := make(map[string]interface{}, len(spec.Bounds))
			for _, b := range spec.Bounds {
				if rng.Float64() < mutRate {
					child[b.Name] = sampleGene(rng, b)
				} else if rng.Intn(2) == 0 {
					child[b.Name] = p1[b.Name]
				} else {
					child[b.Name] = p2[b.Name]
				}
			}
			next = append(next, child)
		}
		pop = next
	}

	sortCandidates(allResults)
	if err := writeSummary(spec.OutDir, "ga_summary", allResults); err != nil {
		return allResults, err
	}
	return allResults, nil
}
