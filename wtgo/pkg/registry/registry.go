package registry

import (
	"encoding/json"
	"fmt"
	"math"
	"sort"
	"strconv"
	"strings"
	"sync"

	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
)

// MemberSpec describes one Guanheng-managed strategy instance.
type MemberSpec struct {
	InstanceName string                 `json:"instance_name"`
	MemberID     string                 `json:"member_id,omitempty"`
	StrategyID   string                 `json:"strategy_id,omitempty"`
	Entrypoint   string                 `json:"entrypoint"`
	Engine       string                 `json:"engine"` // "cta" | "hft"
	Instruments  []string               `json:"instruments,omitempty"`
	Lot          int                    `json:"lot,omitempty"`
	Slippage     int32                  `json:"slippage,omitempty"`
	RatioSlip    bool                   `json:"ratio_slippage,omitempty"`
	ObserveOnly  bool                   `json:"observe_only,omitempty"`
	Parameters   map[string]interface{} `json:"parameters,omitempty"`
}

// EntryInfo describes a registered Go strategy builder.
type EntryInfo struct {
	Name        string `json:"name"`
	Engine      string `json:"engine"`
	Description string `json:"description"`
}

// CTABuilder constructs a CTA strategy from a MemberSpec.
type CTABuilder func(spec MemberSpec) (cta.Strategy, error)

// HFTBuilder constructs an HFT strategy from a MemberSpec.
type HFTBuilder func(spec MemberSpec) (hft.Strategy, error)

type ctaEntry struct {
	info EntryInfo
	fn   CTABuilder
}

type hftEntry struct {
	info EntryInfo
	fn   HFTBuilder
}

var (
	regMu       sync.RWMutex
	ctaBuilders = make(map[string]ctaEntry)
	hftBuilders = make(map[string]hftEntry)
)

func normKey(s string) string {
	return strings.ToLower(strings.TrimSpace(s))
}

// RegisterCTA registers a CTA strategy builder under name.
func RegisterCTA(name, desc string, fn CTABuilder) {
	key := normKey(name)
	if key == "" || fn == nil {
		return
	}
	regMu.Lock()
	defer regMu.Unlock()
	ctaBuilders[key] = ctaEntry{
		info: EntryInfo{Name: key, Engine: "cta", Description: desc},
		fn:   fn,
	}
}

// RegisterHFT registers an HFT strategy builder under name.
func RegisterHFT(name, desc string, fn HFTBuilder) {
	key := normKey(name)
	if key == "" || fn == nil {
		return
	}
	regMu.Lock()
	defer regMu.Unlock()
	hftBuilders[key] = hftEntry{
		info: EntryInfo{Name: key, Engine: "hft", Description: desc},
		fn:   fn,
	}
}

// BuildCTA builds a registered CTA strategy from spec.
func BuildCTA(spec MemberSpec) (cta.Strategy, error) {
	if eng := normKey(spec.Engine); eng != "" && eng != "cta" {
		return nil, fmt.Errorf("expected cta engine for %q, got %q", spec.Entrypoint, spec.Engine)
	}
	key := normKey(spec.Entrypoint)
	regMu.RLock()
	ent, ok := ctaBuilders[key]
	regMu.RUnlock()
	if !ok {
		return nil, fmt.Errorf("unknown cta strategy %q", spec.Entrypoint)
	}
	return ent.fn(spec)
}

// BuildHFT builds a registered HFT strategy from spec.
func BuildHFT(spec MemberSpec) (hft.Strategy, error) {
	if eng := normKey(spec.Engine); eng != "" && eng != "hft" {
		return nil, fmt.Errorf("expected hft engine for %q, got %q", spec.Entrypoint, spec.Engine)
	}
	key := normKey(spec.Entrypoint)
	regMu.RLock()
	ent, ok := hftBuilders[key]
	regMu.RUnlock()
	if !ok {
		return nil, fmt.Errorf("unknown hft strategy %q", spec.Entrypoint)
	}
	return ent.fn(spec)
}

// List returns all registered strategies sorted by engine then name.
func List() []EntryInfo {
	regMu.RLock()
	out := make([]EntryInfo, 0, len(ctaBuilders)+len(hftBuilders))
	for _, e := range ctaBuilders {
		out = append(out, e.info)
	}
	for _, e := range hftBuilders {
		out = append(out, e.info)
	}
	regMu.RUnlock()
	sort.Slice(out, func(i, j int) bool {
		if out[i].Engine != out[j].Engine {
			return out[i].Engine < out[j].Engine
		}
		return out[i].Name < out[j].Name
	})
	return out
}

// Has reports whether a strategy is registered for the given engine and name.
func Has(engine, name string) bool {
	eng := normKey(engine)
	key := normKey(name)
	regMu.RLock()
	defer regMu.RUnlock()
	switch eng {
	case "cta":
		_, ok := ctaBuilders[key]
		return ok
	case "hft":
		_, ok := hftBuilders[key]
		return ok
	default:
		return false
	}
}

// PrimaryCode returns spec.Instruments[0] if non-empty, else ParamString(spec.Parameters, "code", "").
func PrimaryCode(spec MemberSpec) string {
	if len(spec.Instruments) > 0 {
		if c := strings.TrimSpace(spec.Instruments[0]); c != "" {
			return c
		}
	}
	return ParamString(spec.Parameters, "code", "")
}

// ParamString reads a string parameter from params with fallback def.
func ParamString(params map[string]interface{}, key, def string) string {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok || raw == nil {
		return def
	}
	switch v := raw.(type) {
	case string:
		if s := strings.TrimSpace(v); s != "" {
			return s
		}
		return def
	default:
		if s := strings.TrimSpace(fmt.Sprintf("%v", v)); s != "" {
			return s
		}
		return def
	}
}

func parseInt(raw interface{}) (int, bool) {
	if raw == nil {
		return 0, false
	}
	switch v := raw.(type) {
	case int:
		return v, true
	case int32:
		return int(v), true
	case int64:
		return int(v), true
	case uint:
		return int(v), true
	case uint32:
		return int(v), true
	case uint64:
		return int(v), true
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return 0, false
		}
		return int(v), true
	case float32:
		f := float64(v)
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, false
		}
		return int(f), true
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return int(i), true
		}
		if f, err := v.Float64(); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			return int(f), true
		}
	case string:
		s := strings.TrimSpace(v)
		if s == "" {
			return 0, false
		}
		if i, err := strconv.Atoi(s); err == nil {
			return i, true
		}
		if f, err := strconv.ParseFloat(s, 64); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			return int(f), true
		}
	}
	return 0, false
}

func parseFloat(raw interface{}) (float64, bool) {
	if raw == nil {
		return 0, false
	}
	switch v := raw.(type) {
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return 0, false
		}
		return v, true
	case float32:
		f := float64(v)
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return 0, false
		}
		return f, true
	case int:
		return float64(v), true
	case int32:
		return float64(v), true
	case int64:
		return float64(v), true
	case uint:
		return float64(v), true
	case uint32:
		return float64(v), true
	case uint64:
		return float64(v), true
	case json.Number:
		if f, err := v.Float64(); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			return f, true
		}
	case string:
		if f, err := strconv.ParseFloat(strings.TrimSpace(v), 64); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			return f, true
		}
	}
	return 0, false
}

func parseBool(raw interface{}) (bool, bool) {
	if raw == nil {
		return false, false
	}
	switch v := raw.(type) {
	case bool:
		return v, true
	case string:
		if b, err := strconv.ParseBool(strings.TrimSpace(v)); err == nil {
			return b, true
		}
	case int:
		return v != 0, true
	case int32:
		return v != 0, true
	case int64:
		return v != 0, true
	case uint:
		return v != 0, true
	case uint32:
		return v != 0, true
	case uint64:
		return v != 0, true
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return false, false
		}
		return v != 0, true
	case float32:
		f := float64(v)
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return false, false
		}
		return f != 0, true
	case json.Number:
		if f, err := v.Float64(); err == nil && !math.IsNaN(f) && !math.IsInf(f, 0) {
			return f != 0, true
		}
	}
	return false, false
}

// ParamInt reads an integer parameter from params with fallback def.
func ParamInt(params map[string]interface{}, key string, def int) int {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok {
		return def
	}
	if v, ok := parseInt(raw); ok {
		return v
	}
	return def
}

// ParamFloat reads a floating-point parameter from params with fallback def.
func ParamFloat(params map[string]interface{}, key string, def float64) float64 {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok {
		return def
	}
	if v, ok := parseFloat(raw); ok {
		return v
	}
	return def
}

// ParamBool reads a boolean parameter from params with fallback def.
func ParamBool(params map[string]interface{}, key string, def bool) bool {
	if params == nil {
		return def
	}
	raw, ok := params[key]
	if !ok {
		return def
	}
	if v, ok := parseBool(raw); ok {
		return v
	}
	return def
}
