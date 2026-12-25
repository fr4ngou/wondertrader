package wtdtservo

import (
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"

	"wondertrader/wtgo/internal/tools"
	"wondertrader/wtgo/pkg/cta"
)

// Context is a read-only bar query context backed by WtDtServo (local DSB + adjfactors.json).
// It satisfies strategy-side bar interfaces such as screener.BarContext.
type Context struct {
	runtimeDir string
	cfgFile    string
	logCfg     string
	tradeDate  uint32
	endTime    uint64
	// FetchFn optionally overrides the underlying tools.DtServoGetBarsByCount call for testing.
	FetchFn func(stdCode, period string, count uint32, endTime uint64) ([]cta.Bar, error)
}

// New constructs a read-only Context backed by WtDtServo.
func New(runtimeDir, cfgFile, logCfg string, tradeDate uint32, endTime uint64) *Context {
	return &Context{
		runtimeDir: runtimeDir,
		cfgFile:    cfgFile,
		logCfg:     logCfg,
		tradeDate:  tradeDate,
		endTime:    endTime,
	}
}

// GetBars fetches up to count historical bars ending at endTime.
func (c *Context) GetBars(stdCode, period string, count uint32) ([]cta.Bar, error) {
	if c.FetchFn != nil {
		return c.FetchFn(stdCode, period, count, c.endTime)
	}
	return tools.DtServoGetBarsByCount(c.runtimeDir, c.cfgFile, c.logCfg, stdCode, period, count, c.endTime)
}

// GetDate returns the configured trade date (YYYYMMDD).
func (c *Context) GetDate() uint32 {
	return c.tradeDate
}

// ClearCache releases cached data held by WtDtServo.
func (c *Context) ClearCache() error {
	return tools.DtServoClearCache(c.runtimeDir)
}

// StaticContext is an in-memory bar context intended for tests and offline evaluation.
type StaticContext struct {
	Date uint32
	Bars map[string][]cta.Bar
}

// GetBars looks up exact stdCode, falling back to the base code without trailing '+'/'-'.
// It returns a fresh copy of up to the last count bars.
func (c *StaticContext) GetBars(stdCode, _ string, count uint32) ([]cta.Bar, error) {
	if c.Bars == nil {
		return nil, nil
	}
	src, ok := c.Bars[stdCode]
	if !ok {
		if base, _, err := cta.ParseStdCode(stdCode); err == nil {
			src, ok = c.Bars[base]
		}
	}
	if !ok || len(src) == 0 {
		return nil, nil
	}
	if count > 0 && len(src) > int(count) {
		src = src[len(src)-int(count):]
	}
	out := make([]cta.Bar, len(src))
	copy(out, src)
	return out, nil
}

// GetDate returns the static trading date (YYYYMMDD).
func (c *StaticContext) GetDate() uint32 {
	return c.Date
}

// LoadUniverseFromContracts parses a WonderTrader contracts.json file and returns
// sorted unique EXCHANGE.PRODUCT.CODE standard codes.
func LoadUniverseFromContracts(path string) ([]string, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("wtdtservo: read contracts file %s: %w", path, err)
	}
	var doc map[string]map[string]struct {
		Product string `json:"product"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("wtdtservo: parse contracts file %s: %w", path, err)
	}
	seen := make(map[string]struct{})
	out := make([]string, 0)
	for exchg, entries := range doc {
		ex := strings.TrimSpace(exchg)
		if ex == "" {
			continue
		}
		for code, info := range entries {
			cd := strings.TrimSpace(code)
			prod := strings.TrimSpace(info.Product)
			if cd == "" || prod == "" {
				continue
			}
			stdCode := ex + "." + prod + "." + cd
			if _, ok := seen[stdCode]; ok {
				continue
			}
			seen[stdCode] = struct{}{}
			out = append(out, stdCode)
		}
	}
	sort.Strings(out)
	return out, nil
}
