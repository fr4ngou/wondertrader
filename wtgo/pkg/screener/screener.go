package screener

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strings"
	"sync"

	"wondertrader/wtgo/pkg/cta"
)

// BarContext is the minimal read-only bar query interface required by screeners.
// It is satisfied automatically by cta.Context, sel.Context, and hft.Context.
type BarContext interface {
	GetBars(stdCode, period string, count uint32) ([]cta.Bar, error)
	GetDate() uint32
}

// Pick represents a single symbol selected by a screener or pipeline.
type Pick struct {
	Code   string         `json:"code"`
	Score  float64        `json:"score"`
	Reason string         `json:"reason"`
	Meta   map[string]any `json:"meta,omitempty"`
}

// Options configures bar retrieval, filtering, and screener parameters.
type Options struct {
	Period            string
	Adjust            string // "hfq" (default), "qfq", or "none"
	TopN              int
	ExcludeCurrentDay bool
	Params            map[string]any
}

// Info describes a registered screener.
type Info struct {
	Name        string `json:"name"`
	Description string `json:"description"`
}

// Screener defines a cross-sectional or single-symbol stock/ETF screener.
type Screener interface {
	Name() string
	Description() string
	Screen(ctx BarContext, universe []string, opts Options) ([]Pick, error)
}

var (
	regMu     sync.RWMutex
	screeners = make(map[string]Screener)
)

func normName(name string) string {
	return strings.ToLower(strings.TrimSpace(name))
}

// Register adds a screener to the global registry.
func Register(s Screener) error {
	if s == nil {
		return fmt.Errorf("screener: cannot register nil screener")
	}
	name := normName(s.Name())
	if name == "" {
		return fmt.Errorf("screener: name must not be empty")
	}
	regMu.Lock()
	defer regMu.Unlock()
	if _, exists := screeners[name]; exists {
		return fmt.Errorf("screener: %q already registered", name)
	}
	screeners[name] = s
	return nil
}

// MustRegister registers a screener and panics if registration fails.
func MustRegister(s Screener) {
	if err := Register(s); err != nil {
		panic(err)
	}
}

// Get retrieves a registered screener by name (case-insensitive).
func Get(name string) (Screener, bool) {
	regMu.RLock()
	defer regMu.RUnlock()
	s, ok := screeners[normName(name)]
	return s, ok
}

// List returns metadata for all registered screeners sorted by name.
func List() []Info {
	regMu.RLock()
	out := make([]Info, 0, len(screeners))
	for _, s := range screeners {
		out = append(out, Info{
			Name:        normName(s.Name()),
			Description: s.Description(),
		})
	}
	regMu.RUnlock()
	sort.Slice(out, func(i, j int) bool {
		return out[i].Name < out[j].Name
	})
	return out
}

// FormatCode strips any existing trailing '+'/'-' adjustment suffix via cta.ParseStdCode
// and applies the requested adjustment mode: "hfq" (default) -> "+", "qfq" -> "-", "none" -> "".
func FormatCode(code, adjust string) (string, error) {
	sym, _, err := cta.ParseStdCode(code)
	if err != nil {
		return "", err
	}
	switch strings.ToLower(strings.TrimSpace(adjust)) {
	case "", "hfq":
		return sym + "+", nil
	case "qfq":
		return sym + "-", nil
	case "none":
		return sym, nil
	default:
		return "", fmt.Errorf("screener: unsupported adjust mode %q (expected hfq, qfq, or none)", adjust)
	}
}

func isFinite(v float64) bool {
	return !math.IsNaN(v) && !math.IsInf(v, 0)
}

func isValidBar(b cta.Bar) bool {
	return isFinite(b.Open) &&
		isFinite(b.High) &&
		isFinite(b.Low) &&
		isFinite(b.Close) &&
		isFinite(b.Volume) &&
		isFinite(b.Money)
}

func barTradeDate(b cta.Bar) uint32 {
	if b.Date > 0 {
		if b.Date > 99999999 {
			return b.Date / 10000
		}
		return b.Date
	}
	for _, ts := range [2]uint64{b.CloseTime, b.RawTime} {
		if ts == 0 {
			continue
		}
		if ts >= 199000000000 {
			return uint32(ts / 10000)
		}
		if ts > 99999999 {
			return uint32(ts/10000 + 19900000)
		}
	}
	return 0
}

// FetchBars normalizes period/code options, optionally excludes the current trading day's
// incomplete bar, and drops any bars with non-finite (NaN/Inf) OHLC, Volume, or Money values.
func FetchBars(ctx BarContext, code string, count uint32, opts Options) ([]cta.Bar, error) {
	if ctx == nil {
		return nil, fmt.Errorf("screener: nil BarContext")
	}
	rawPeriod := strings.TrimSpace(opts.Period)
	if rawPeriod == "" {
		rawPeriod = "d1"
	}
	period, err := cta.NormalizePeriod(rawPeriod)
	if err != nil {
		return nil, err
	}
	fmtCode, err := FormatCode(code, opts.Adjust)
	if err != nil {
		return nil, err
	}
	if count == 0 {
		return nil, nil
	}

	reqCount := count
	if opts.ExcludeCurrentDay && reqCount < math.MaxUint32 {
		reqCount++
	}
	raw, err := ctx.GetBars(fmtCode, period, reqCount)
	if err != nil {
		return nil, err
	}
	if len(raw) == 0 {
		return nil, nil
	}

	end := len(raw)
	if opts.ExcludeCurrentDay {
		curDate := ctx.GetDate()
		for end > 0 && curDate > 0 && barTradeDate(raw[end-1]) == curDate {
			end--
		}
	}

	out := make([]cta.Bar, 0, end)
	for i := 0; i < end; i++ {
		if isValidBar(raw[i]) {
			out = append(out, raw[i])
		}
	}
	if uint32(len(out)) > count {
		out = out[len(out)-int(count):]
	}
	return out, nil
}

// Run executes a single registered screener, strips any trailing '+'/'-' adjustment suffix
// from returned codes via cta.ParseStdCode, drops non-finite scores, sorts deterministically
// by Score descending then Code ascending, and applies opts.TopN.
func Run(name string, ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	if ctx == nil {
		return nil, fmt.Errorf("screener: nil BarContext")
	}
	s, ok := Get(name)
	if !ok {
		return nil, fmt.Errorf("screener: unknown screener %q", name)
	}
	raw, err := s.Screen(ctx, uniqueUniverse(universe), opts)
	if err != nil {
		return nil, err
	}
	out := make([]Pick, 0, len(raw))
	for _, pk := range raw {
		if !isFinite(pk.Score) {
			continue
		}
		if sym, _, err := cta.ParseStdCode(pk.Code); err == nil {
			pk.Code = sym
		}
		out = append(out, pk)
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Score != out[j].Score {
			return out[i].Score > out[j].Score
		}
		return out[i].Code < out[j].Code
	})
	if opts.TopN > 0 && len(out) > opts.TopN {
		out = out[:opts.TopN]
	}
	return out, nil
}

func cloneMap(src map[string]any) map[string]any {
	if len(src) == 0 {
		return nil
	}
	dst := make(map[string]any, len(src))
	for k, v := range src {
		dst[k] = v
	}
	return dst
}

func stageParams(stageName string, stageNames map[string]struct{}, params map[string]any) map[string]any {
	if len(params) == 0 {
		return nil
	}
	nested := false
	var matched map[string]any
	for k, v := range params {
		nk := normName(k)
		if _, ok := stageNames[nk]; !ok {
			continue
		}
		if sub, ok := v.(map[string]any); ok {
			nested = true
			if nk == stageName {
				matched = sub
			}
		}
	}
	if nested {
		return matched
	}
	return params
}

// RunPipeline AND-chains multiple screeners: each stage filters the previous stage's picked codes,
// merges reasons with "; ", namespaces metadata under each stage's name, preserves the final
// stage's deterministic score ordering, and applies opts.TopN only at the end.
//
// opts.Params may be either a flat parameter map forwarded to every stage or a per-screener
// nested map keyed by screener name (e.g. {"ma_volume": {"vol_window": 5}}).
func RunPipeline(names []string, ctx BarContext, universe []string, opts Options) ([]Pick, error) {
	if ctx == nil {
		return nil, fmt.Errorf("screener: nil BarContext")
	}
	if len(names) == 0 {
		return nil, fmt.Errorf("screener: pipeline requires at least one screener")
	}

	stages := make([]Screener, 0, len(names))
	stageNameSet := make(map[string]struct{}, len(names))
	for _, rawName := range names {
		key := normName(rawName)
		s, ok := Get(key)
		if !ok {
			return nil, fmt.Errorf("screener: unknown screener %q", rawName)
		}
		stages = append(stages, s)
		stageNameSet[normName(s.Name())] = struct{}{}
	}

	stageOpts := opts
	stageOpts.TopN = 0

	curUniverse := universe
	prevReasons := make(map[string]string)
	prevMeta := make(map[string]map[string]any)
	var finalPicks []Pick

	for i, p := range stages {
		stageName := normName(p.Name())
		stageOpts.Params = stageParams(stageName, stageNameSet, opts.Params)
		picks, err := Run(stageName, ctx, curUniverse, stageOpts)
		if err != nil {
			return nil, err
		}
		if len(picks) == 0 {
			return []Pick{}, nil
		}

		nextUniverse := make([]string, 0, len(picks))
		nextReasons := make(map[string]string, len(picks))
		nextMeta := make(map[string]map[string]any, len(picks))

		for j := range picks {
			code := picks[j].Code
			reason := picks[j].Reason
			if i > 0 {
				if pr := prevReasons[code]; pr != "" {
					if reason != "" {
						reason = pr + "; " + reason
					} else {
						reason = pr
					}
				}
			}
			picks[j].Reason = reason
			nextReasons[code] = reason

			merged := make(map[string]any)
			if i > 0 {
				for k, v := range prevMeta[code] {
					merged[k] = v
				}
			}
			if len(picks[j].Meta) > 0 {
				merged[stageName] = cloneMap(picks[j].Meta)
			}
			if len(merged) > 0 {
				picks[j].Meta = merged
				nextMeta[code] = merged
			} else {
				picks[j].Meta = nil
			}
			nextUniverse = append(nextUniverse, code)
		}

		curUniverse = nextUniverse
		prevReasons = nextReasons
		prevMeta = nextMeta
		finalPicks = picks
	}

	if opts.TopN > 0 && len(finalPicks) > opts.TopN {
		finalPicks = finalPicks[:opts.TopN]
	}
	return finalPicks, nil
}

// ParamInt reads an integer parameter from params, falling back to def.
func ParamInt(params map[string]any, key string, def int) int {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok || raw == nil {
		return def
	}
	switch v := raw.(type) {
	case int:
		return v
	case int64:
		return int(v)
	case uint:
		return int(v)
	case float64:
		if !isFinite(v) {
			return def
		}
		return int(v)
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return int(i)
		}
		if f, err := v.Float64(); err == nil && isFinite(f) {
			return int(f)
		}
	}
	return def
}

// ParamFloat reads a float64 parameter from params, falling back to def.
func ParamFloat(params map[string]any, key string, def float64) float64 {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok || raw == nil {
		return def
	}
	switch v := raw.(type) {
	case float64:
		if !isFinite(v) {
			return def
		}
		return v
	case int:
		return float64(v)
	case int64:
		return float64(v)
	case uint:
		return float64(v)
	case json.Number:
		if f, err := v.Float64(); err == nil && isFinite(f) {
			return f
		}
	}
	return def
}

// ParamString reads a string parameter from params, falling back to def.
func ParamString(params map[string]any, key, def string) string {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok || raw == nil {
		return def
	}
	if s, ok := raw.(string); ok {
		if trimmed := strings.TrimSpace(s); trimmed != "" {
			return trimmed
		}
	}
	return def
}

func uniqueUniverse(universe []string) []string {
	seen := make(map[string]struct{}, len(universe))
	out := make([]string, 0, len(universe))
	for _, raw := range universe {
		code, _, err := cta.ParseStdCode(raw)
		if err != nil {
			continue
		}
		if _, ok := seen[code]; ok {
			continue
		}
		seen[code] = struct{}{}
		out = append(out, code)
	}
	return out
}
