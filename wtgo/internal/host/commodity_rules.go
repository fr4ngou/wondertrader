package host

import (
	"encoding/json"
	"fmt"
	"math"
	"os"

	"wondertrader/wtgo/pkg/cta"
)

type rawCommodityEntry struct {
	TradeMode int     `json:"trademode"`
	MinLots   float64 `json:"minlots"`
	LotsTick  float64 `json:"lotstick"`
}

// LoadCommodityRules parses a WonderTrader commodities.json file into per-product
// CommodityRule entries keyed by "<EXCHG>.<PRODUCT>" (e.g., "SSE.ETF", "SZSE.STK").
// If path is empty, it returns (nil, nil).
func LoadCommodityRules(path string) (map[string]cta.CommodityRule, error) {
	if path == "" {
		return nil, nil
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read commodities file %s: %w", path, err)
	}
	var doc map[string]map[string]rawCommodityEntry
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("parse commodities file %s: %w", path, err)
	}
	rules := make(map[string]cta.CommodityRule)
	for exchg, prods := range doc {
		for prod, info := range prods {
			longOnly := info.TradeMode == 1 || info.TradeMode == 2
			minLots := int(math.Round(info.MinLots))
			if minLots <= 0 && info.LotsTick > 0 {
				minLots = int(math.Round(info.LotsTick))
			}
			if longOnly || minLots > 0 {
				rules[exchg+"."+prod] = cta.CommodityRule{
					LongOnly: longOnly,
					MinLots:  minLots,
				}
			}
		}
	}
	return rules, nil
}
