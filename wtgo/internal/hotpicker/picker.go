package hotpicker

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

// DailyStat represents one contract's daily volume, open interest, and optional close price.
type DailyStat struct {
	Date     uint32  `json:"date"`
	Exchg    string  `json:"exchg"`
	Product  string  `json:"product"`
	Contract string  `json:"contract"` // e.g., "IF2401" or CZCE "MA001"
	Volume   float64 `json:"volume"`
	Hold     float64 `json:"hold"`
	Close    float64 `json:"close,omitempty"`
}

// SwitchRule matches WonderTrader hots.json / seconds.json entry schema.
type SwitchRule struct {
	Date     uint32  `json:"date"`
	From     string  `json:"from"`
	To       string  `json:"to"`
	OldClose float64 `json:"oldclose,omitempty"`
	NewClose float64 `json:"newclose,omitempty"`
}

// RuleBook maps exchg -> product -> []SwitchRule.
type RuleBook map[string]map[string][]SwitchRule

// Config controls dominant/sub-dominant contract switching.
type Config struct {
	ConfirmDays int  `json:"confirm_days"` // consecutive days candidate leads before switching (default 1)
	UseHold     bool `json:"use_hold"`     // rank by volume+hold (true) or volume only (false)
}

func metric(s DailyStat, useHold bool) float64 {
	if useHold {
		return s.Volume + s.Hold
	}
	return s.Volume
}

// parseDeliveryYM extracts a numeric YYYYMM delivery month from a futures contract code.
// Supports both standard 4-digit YYMM (e.g. IF2401 -> 202401) and CZCE 3-digit YMM
// with decade wraparound relative to refDate (e.g. MA912 -> 201912, MA001 -> 202001).
func parseDeliveryYM(contract string, refDate uint32) (int, bool) {
	s := strings.TrimSpace(contract)
	i := len(s)
	for i > 0 && s[i-1] >= '0' && s[i-1] <= '9' {
		i--
	}
	digits := s[i:]
	if len(digits) == 4 {
		yy, err1 := strconv.Atoi(digits[:2])
		mm, err2 := strconv.Atoi(digits[2:])
		if err1 == nil && err2 == nil && mm >= 1 && mm <= 12 {
			return (2000+yy)*100 + mm, true
		}
	}
	if len(digits) == 3 {
		yDigit, err1 := strconv.Atoi(digits[:1])
		mm, err2 := strconv.Atoi(digits[1:])
		if err1 == nil && err2 == nil && mm >= 1 && mm <= 12 {
			refYear := int(refDate / 10000)
			if refYear < 1990 {
				refYear = 2020
			}
			decade := (refYear / 10) * 10
			bestYear := decade + yDigit
			bestDist := absInt(bestYear - refYear)
			for _, cand := range []int{decade - 10 + yDigit, decade + 10 + yDigit} {
				dist := absInt(cand - refYear)
				if dist < bestDist {
					bestYear = cand
					bestDist = dist
				}
			}
			return bestYear*100 + mm, true
		}
	}
	return 0, false
}

func absInt(x int) int {
	if x < 0 {
		return -x
	}
	return x
}

func compareContracts(a, b string, refDate uint32) int {
	if a == b {
		return 0
	}
	ymA, okA := parseDeliveryYM(a, refDate)
	ymB, okB := parseDeliveryYM(b, refDate)
	if okA && okB && ymA != ymB {
		if ymA < ymB {
			return -1
		}
		return 1
	}
	if a < b {
		return -1
	}
	return 1
}

// Pick computes dominant (hots) and sub-dominant (seconds) switch rules with no-backward-roll guard.
func Pick(stats []DailyStat, cfg Config) (hots RuleBook, seconds RuleBook) {
	if cfg.ConfirmDays <= 0 {
		cfg.ConfirmDays = 1
	}
	hots = make(RuleBook)
	seconds = make(RuleBook)

	type prodKey struct{ exchg, prod string }
	grouped := make(map[prodKey]map[uint32][]DailyStat)
	for _, s := range stats {
		pk := prodKey{s.Exchg, s.Product}
		if grouped[pk] == nil {
			grouped[pk] = make(map[uint32][]DailyStat)
		}
		grouped[pk][s.Date] = append(grouped[pk][s.Date], s)
	}

	for pk, byDate := range grouped {
		dates := make([]uint32, 0, len(byDate))
		for d := range byDate {
			dates = append(dates, d)
		}
		sort.Slice(dates, func(i, j int) bool { return dates[i] < dates[j] })

		var curHot, curSec, pendingHot string
		pendingStreak := 0

		for _, d := range dates {
			list := append([]DailyStat(nil), byDate[d]...)
			closeByContract := make(map[string]float64, len(list))
			for _, item := range list {
				closeByContract[item.Contract] = item.Close
			}
			sort.SliceStable(list, func(i, j int) bool {
				mi, mj := metric(list[i], cfg.UseHold), metric(list[j], cfg.UseHold)
				if mi != mj {
					return mi > mj
				}
				return compareContracts(list[i].Contract, list[j].Contract, d) > 0
			})
			topHot := list[0].Contract

			if curHot == "" {
				curHot = topHot
				appendRule(hots, pk.exchg, pk.prod, SwitchRule{
					Date: d, From: "", To: curHot, NewClose: closeByContract[curHot],
				})
			} else if topHot != curHot && compareContracts(topHot, curHot, d) > 0 { // no backward roll to older contract month
				if topHot == pendingHot {
					pendingStreak++
				} else {
					pendingHot = topHot
					pendingStreak = 1
				}
				if pendingStreak >= cfg.ConfirmDays {
					appendRule(hots, pk.exchg, pk.prod, SwitchRule{
						Date: d, From: curHot, To: topHot,
						OldClose: closeByContract[curHot], NewClose: closeByContract[topHot],
					})
					curHot = topHot
					pendingHot = ""
					pendingStreak = 0
				}
			} else {
				pendingHot = ""
				pendingStreak = 0
			}

			topSec := ""
			for _, item := range list {
				if item.Contract != curHot {
					topSec = item.Contract
					break
				}
			}
			if topSec != "" && topSec != curHot {
				if curSec == "" {
					curSec = topSec
					appendRule(seconds, pk.exchg, pk.prod, SwitchRule{
						Date: d, From: "", To: curSec, NewClose: closeByContract[curSec],
					})
				} else if curSec == curHot || (topSec != curSec && compareContracts(topSec, curSec, d) > 0) {
					appendRule(seconds, pk.exchg, pk.prod, SwitchRule{
						Date: d, From: curSec, To: topSec,
						OldClose: closeByContract[curSec], NewClose: closeByContract[topSec],
					})
					curSec = topSec
				}
			}
		}
	}
	return hots, seconds
}

func appendRule(rb RuleBook, exchg, prod string, r SwitchRule) {
	if rb[exchg] == nil {
		rb[exchg] = make(map[string][]SwitchRule)
	}
	rb[exchg][prod] = append(rb[exchg][prod], r)
}

// WriteHotFiles writes WT-compatible hots.json and seconds.json to outDir.
func WriteHotFiles(outDir string, hots, seconds RuleBook) (hotsPath, secPath string, err error) {
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", "", err
	}
	hotsPath = filepath.Join(outDir, "hots.json")
	secPath = filepath.Join(outDir, "seconds.json")
	hb, err := json.MarshalIndent(hots, "", "  ")
	if err != nil {
		return "", "", err
	}
	sb, err := json.MarshalIndent(seconds, "", "  ")
	if err != nil {
		return "", "", err
	}
	if err := os.WriteFile(hotsPath, hb, 0o644); err != nil {
		return "", "", err
	}
	if err := os.WriteFile(secPath, sb, 0o644); err != nil {
		return "", "", err
	}
	return hotsPath, secPath, nil
}

// LoadStatsJSON reads a JSON array of DailyStat entries.
func LoadStatsJSON(path string) ([]DailyStat, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var out []DailyStat
	if err := json.Unmarshal(raw, &out); err != nil {
		return nil, fmt.Errorf("parse stats JSON %s: %w", path, err)
	}
	return out, nil
}
