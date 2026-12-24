package hotpicker

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

func TestPickDominantRollAndNoBackwardRoll(t *testing.T) {
	stats := []DailyStat{
		{Date: 20240102, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 1000, Hold: 500},
		{Date: 20240102, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 400, Hold: 300},
		// Day 2: IF2402 overtakes (streak=1, confirm=2 -> no switch yet)
		{Date: 20240103, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 500, Hold: 300},
		{Date: 20240103, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 1200, Hold: 800},
		// Day 3: IF2402 overtakes again (streak=2 -> switch!)
		{Date: 20240104, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 400, Hold: 200},
		{Date: 20240104, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 1500, Hold: 900},
		// Day 4: older IF2401 spikes -> must NOT roll backward!
		{Date: 20240105, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 9000, Hold: 9000},
		{Date: 20240105, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 1000, Hold: 800},
		{Date: 20240106, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 9000, Hold: 9000},
		{Date: 20240106, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 1000, Hold: 800},
	}

	hots, secs := Pick(stats, Config{ConfirmDays: 2, UseHold: true})
	rules := hots["CFFEX"]["IF"]
	if len(rules) != 2 {
		t.Fatalf("expected 2 hot rules (initial + forward roll, no backward roll), got %+v", rules)
	}
	if rules[0].To != "IF2401" || rules[1].From != "IF2401" || rules[1].To != "IF2402" || rules[1].Date != 20240104 {
		t.Fatalf("unexpected hot rules: %+v", rules)
	}
	if len(secs["CFFEX"]["IF"]) == 0 {
		t.Fatalf("expected sub-dominant rules populated")
	}

	out := t.TempDir()
	hp, sp, err := WriteHotFiles(out, hots, secs)
	if err != nil {
		t.Fatal(err)
	}
	for _, p := range []string{hp, sp} {
		if info, serr := os.Stat(p); serr != nil || info.Size() == 0 {
			t.Fatalf("expected non-empty %s", filepath.Base(p))
		}
	}
}

func TestPickSecondaryNeverEqualsHot(t *testing.T) {
	stats := []DailyStat{
		{Date: 20240102, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 1000, Hold: 500},
		{Date: 20240102, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 600, Hold: 400},
		{Date: 20240102, Exchg: "CFFEX", Product: "IF", Contract: "IF2403", Volume: 200, Hold: 100},
		// Day 2: IF2402 becomes hot -> sec must move away from IF2402 (never sec == hot)
		{Date: 20240103, Exchg: "CFFEX", Product: "IF", Contract: "IF2402", Volume: 2000, Hold: 1000},
		{Date: 20240103, Exchg: "CFFEX", Product: "IF", Contract: "IF2403", Volume: 900, Hold: 500},
		{Date: 20240103, Exchg: "CFFEX", Product: "IF", Contract: "IF2401", Volume: 300, Hold: 100},
	}
	hots, secs := Pick(stats, Config{ConfirmDays: 1, UseHold: true})
	hRules := hots["CFFEX"]["IF"]
	sRules := secs["CFFEX"]["IF"]
	if hRules[len(hRules)-1].To != "IF2402" {
		t.Fatalf("expected final hot=IF2402, got %+v", hRules)
	}
	if sRules[len(sRules)-1].To == "IF2402" {
		t.Fatalf("secondary contract must not equal hot contract: %+v", sRules)
	}
}

func TestPickCZCEDecadeWraparoundAndClosePrices(t *testing.T) {
	stats := []DailyStat{
		{Date: 20191210, Exchg: "CZCE", Product: "MA", Contract: "MA912", Volume: 2000, Hold: 1000, Close: 2100.5},
		{Date: 20191210, Exchg: "CZCE", Product: "MA", Contract: "MA001", Volume: 800, Hold: 500, Close: 2150.0},
		// Day 2: MA001 (2020-01) overtakes MA912 (2019-12) -> must roll forward despite "MA001" < "MA912" lexicographically!
		{Date: 20191211, Exchg: "CZCE", Product: "MA", Contract: "MA912", Volume: 500, Hold: 400, Close: 2110.0},
		{Date: 20191211, Exchg: "CZCE", Product: "MA", Contract: "MA001", Volume: 3000, Hold: 1800, Close: 2165.5},
		// Day 3: MA912 spikes again -> must NOT roll backward!
		{Date: 20191212, Exchg: "CZCE", Product: "MA", Contract: "MA912", Volume: 9000, Hold: 9000, Close: 2120.0},
		{Date: 20191212, Exchg: "CZCE", Product: "MA", Contract: "MA001", Volume: 1000, Hold: 1000, Close: 2170.0},
	}

	hots, secs := Pick(stats, Config{ConfirmDays: 1, UseHold: true})
	rules := hots["CZCE"]["MA"]
	if len(rules) != 2 {
		t.Fatalf("expected 2 hot rules (MA912 -> MA001, no backward roll), got %+v", rules)
	}
	if rules[0].To != "MA912" || rules[0].NewClose != 2100.5 {
		t.Fatalf("unexpected initial rule: %+v", rules[0])
	}
	if rules[1].From != "MA912" || rules[1].To != "MA001" || rules[1].OldClose != 2110.0 || rules[1].NewClose != 2165.5 {
		t.Fatalf("unexpected roll rule with closes: %+v", rules[1])
	}

	out := t.TempDir()
	hp, _, err := WriteHotFiles(out, hots, secs)
	if err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(hp)
	if err != nil {
		t.Fatal(err)
	}
	var parsed map[string]map[string][]map[string]interface{}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		t.Fatal(err)
	}
	r1 := parsed["CZCE"]["MA"][1]
	if r1["oldclose"] != 2110.0 || r1["newclose"] != 2165.5 {
		t.Fatalf("expected oldclose/newclose in hots.json, got %+v", r1)
	}
}
