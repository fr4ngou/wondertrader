package ghhost

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
	"unicode/utf8"

	"wondertrader/wtgo/internal/host"
	"wondertrader/wtgo/internal/porter"
	"wondertrader/wtgo/pkg/cta"
	"wondertrader/wtgo/pkg/hft"
	"wondertrader/wtgo/pkg/registry"
)

type testIPCEvent struct {
	Event  string
	Detail string
}

type testIPCServer struct {
	ln             net.Listener
	token          string
	mu             sync.Mutex
	allowWrite     bool
	allocPosErr    bool
	allocPos       map[string]float64
	events         []testIPCEvent
	allowCalls     int
	allocReadyReqs []string
	allocPosReq    []string
	turnReports    []AllocTurnReport
	skipReports    []string
	conns          []net.Conn
}

func startTestIPCServer(t *testing.T, token string, allowWrite bool) *testIPCServer {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	srv := &testIPCServer{
		ln:         ln,
		token:      token,
		allowWrite: allowWrite,
		allocPos:   make(map[string]float64),
	}
	go srv.serve()
	t.Cleanup(func() { srv.close() })
	return srv
}

func (s *testIPCServer) addr() string { return s.ln.Addr().String() }

func (s *testIPCServer) close() {
	_ = s.ln.Close()
	s.mu.Lock()
	for _, c := range s.conns {
		_ = c.Close()
	}
	s.conns = nil
	s.mu.Unlock()
}

func (s *testIPCServer) serve() {
	for {
		conn, err := s.ln.Accept()
		if err != nil {
			return
		}
		s.mu.Lock()
		s.conns = append(s.conns, conn)
		s.mu.Unlock()
		go s.handleConn(conn)
	}
}

func (s *testIPCServer) handleConn(conn net.Conn) {
	defer conn.Close()
	sc := bufio.NewScanner(conn)
	sc.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for sc.Scan() {
		var req map[string]interface{}
		resp := map[string]interface{}{"ok": true}
		if err := json.Unmarshal(sc.Bytes(), &req); err != nil {
			resp = map[string]interface{}{"ok": false, "error": err.Error()}
		} else if tok, _ := req["token"].(string); tok != s.token {
			resp = map[string]interface{}{"ok": false, "error": "unauthorized"}
		} else {
			op, _ := req["op"].(string)
			s.mu.Lock()
			switch op {
			case "event":
				evt, _ := req["event"].(string)
				detail, _ := req["detail"].(string)
				s.events = append(s.events, testIPCEvent{Event: evt, Detail: detail})
			case "allow_write":
				s.allowCalls++
				resp["allow"] = s.allowWrite
			case "alloc_ready":
				mid, _ := req["member_id"].(string)
				s.allocReadyReqs = append(s.allocReadyReqs, mid)
			case "alloc_position":
				mid, _ := req["member_id"].(string)
				s.allocPosReq = append(s.allocPosReq, mid)
				if s.allocPosErr {
					resp = map[string]interface{}{"ok": false, "error": "alloc_position failed"}
				} else {
					resp["shares"] = s.allocPos[mid]
				}
			case "alloc_report_turn":
				raw, _ := json.Marshal(req)
				var rep AllocTurnReport
				_ = json.Unmarshal(raw, &rep)
				s.turnReports = append(s.turnReports, rep)
			case "before_run":
				// acknowledged
			case "alloc_report_skipped":
				mid, _ := req["member_id"].(string)
				s.skipReports = append(s.skipReports, mid)
			default:
				resp = map[string]interface{}{"ok": false, "error": "unknown op"}
			}
			s.mu.Unlock()
		}
		b, _ := json.Marshal(resp)
		_, _ = conn.Write(append(b, '\n'))
	}
}

func (s *testIPCServer) hasEvent(evt string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, e := range s.events {
		if e.Event == evt {
			return true
		}
	}
	return false
}

// multiFakeOnlineBackend extends FakeOnlineBackend to support multiple handles and per-handle events.
type multiFakeOnlineBackend struct {
	*porter.FakeOnlineBackend
	mu         sync.Mutex
	nextHandle uint64
	handles    []uint64
	cb         porter.Callbacks
	hftBuys    int
}

func newMultiFakeOnlineBackend() *multiFakeOnlineBackend {
	return &multiFakeOnlineBackend{
		FakeOnlineBackend: porter.NewFakeOnlineBackend(),
		nextHandle:        1,
	}
}

func (m *multiFakeOnlineBackend) RegisterCTACallbacks(cb porter.Callbacks) error {
	m.mu.Lock()
	m.cb = cb
	m.mu.Unlock()
	return m.FakeOnlineBackend.RegisterCTACallbacks(cb)
}

func (m *multiFakeOnlineBackend) RegisterHFTCallbacks(cb porter.Callbacks) error {
	m.mu.Lock()
	m.cb = cb
	m.mu.Unlock()
	return m.FakeOnlineBackend.RegisterHFTCallbacks(cb)
}

func (m *multiFakeOnlineBackend) CreateCTAContext(name string, slippage int32) (uint64, error) {
	m.mu.Lock()
	h := m.nextHandle
	m.nextHandle++
	m.handles = append(m.handles, h)
	m.mu.Unlock()
	return h, nil
}

func (m *multiFakeOnlineBackend) CreateHFTContext(name, trader string, agent bool, slippage int32) (uint64, error) {
	m.mu.Lock()
	h := m.nextHandle
	m.nextHandle++
	m.handles = append(m.handles, h)
	m.mu.Unlock()
	return h, nil
}

func (m *multiFakeOnlineBackend) RunPorter(async bool) error {
	m.mu.Lock()
	handles := append([]uint64(nil), m.handles...)
	cb := m.cb
	events := append([]porter.FakeEvent(nil), m.Events...)
	m.mu.Unlock()

	for _, h := range handles {
		if cb.OnInit != nil {
			cb.OnInit(h)
		}
	}
	for _, ev := range events {
		for _, h := range handles {
			switch ev.Kind {
			case "session_begin":
				if cb.OnSessionEvent != nil {
					cb.OnSessionEvent(h, ev.TradingDate, true)
				}
			case "bar":
				if cb.OnBar != nil {
					cb.OnBar(h, ev.StdCode, ev.Period, ev.Bar)
				}
			case "tick":
				if cb.OnTick != nil {
					cb.OnTick(h, ev.StdCode, ev.Tick)
				}
			case "calc":
				m.CurDate = ev.CurDate
				m.CurTime = ev.CurTime
				if cb.OnCalculate != nil {
					cb.OnCalculate(h, ev.CurDate, ev.CurTime)
				}
			case "session_end":
				if cb.OnSessionEvent != nil {
					cb.OnSessionEvent(h, ev.TradingDate, false)
				}
			}
		}
	}
	return nil
}

func (m *multiFakeOnlineBackend) HFTBuy(h uint64, code string, price, qty float64, tag string, flag int) ([]uint32, error) {
	m.mu.Lock()
	m.hftBuys++
	m.mu.Unlock()
	return []uint32{1}, nil
}

func makeMinuteBar(date uint32, rawTime uint64, closePx float64) cta.Bar {
	return cta.Bar{
		Date:      date,
		RawTime:   rawTime,
		CloseTime: cta.BarCloseTime("m5", date, rawTime),
		Open:      closePx,
		High:      closePx + 0.05,
		Low:       closePx - 0.05,
		Close:     closePx,
		Volume:    1000,
	}
}

func TestRunManagedBacktestCTAAndEmptySchedule(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	outDir := t.TempDir()
	wtCfg := filepath.Join(outDir, "configbt_gh.json")
	if err := os.WriteFile(wtCfg, []byte(`{}`), 0o644); err != nil {
		t.Fatal(err)
	}
	replayPath := filepath.Join(outDir, "replay-progress.json")

	fb := porter.NewFakeBackend()
	// rawTime is YYYYMMDDHHMM - 199000000000 -> for 202401020935: 3401020935
	b1 := makeMinuteBar(20240102, 3401020935, 3.85)
	b2 := makeMinuteBar(20240102, 3401020940, 3.90)
	fb.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	fb.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
		{Kind: "session_end", TradingDate: 20240102},
	}

	err := RunManagedBacktest(fb, nil, GHBacktestSpec{
		OutDir:             outDir,
		WTConfigPath:       wtCfg,
		ReplayProgressPath: replayPath,
		JobID:              "job-1",
		StartTime:          202401020930,
		EndTime:            202401021500,
		Member: registry.MemberSpec{
			InstanceName: "probe_bt",
			Entrypoint:   "probe",
			Engine:       "cta",
			Instruments:  []string{"SSE.ETF.510300"},
			Parameters: map[string]interface{}{
				"period":         "m5",
				"bar_cnt":        10,
				"submit_on_calc": true,
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedBacktest CTA failed: %v", err)
	}

	sumRaw, err := os.ReadFile(filepath.Join(outDir, "gh_backtest_summary.json"))
	if err != nil {
		t.Fatalf("read summary: %v", err)
	}
	var sum ghBacktestSummary
	if err := json.Unmarshal(sumRaw, &sum); err != nil {
		t.Fatal(err)
	}
	if sum.CTAStats == nil || sum.CTAStats.CalcCalls != 1 {
		t.Fatalf("expected CalcCalls=1, got %+v", sum)
	}

	rpRaw, err := os.ReadFile(replayPath)
	if err != nil {
		t.Fatalf("read replay-progress.json: %v", err)
	}
	var rp struct {
		Job    string          `json:"job"`
		Metric string          `json:"metric"`
		Points [][]interface{} `json:"points"`
	}
	if err := json.Unmarshal(rpRaw, &rp); err != nil {
		t.Fatal(err)
	}
	if rp.Job != "job-1" || rp.Metric != "net" || len(rp.Points) != 1 {
		t.Fatalf("unexpected replay-progress.json: %s", string(rpRaw))
	}

	// Equity metric when InitialCapital > 0
	eqOut := t.TempDir()
	eqCfg := filepath.Join(eqOut, "configbt_gh.json")
	_ = os.WriteFile(eqCfg, []byte(`{}`), 0o644)
	eqReplay := filepath.Join(eqOut, "replay-progress.json")
	fbEq := porter.NewFakeBackend()
	fbEq.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	fbEq.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
		{Kind: "session_end", TradingDate: 20240102},
	}
	if err := RunManagedBacktest(fbEq, nil, GHBacktestSpec{
		OutDir:             eqOut,
		WTConfigPath:       eqCfg,
		ReplayProgressPath: eqReplay,
		JobID:              "job-eq",
		InitialCapital:     100000,
		StartTime:          202401020930,
		EndTime:            202401021500,
		Member: registry.MemberSpec{
			InstanceName: "probe_eq",
			Entrypoint:   "probe",
			Engine:       "cta",
			Instruments:  []string{"SSE.ETF.510300"},
			Parameters: map[string]interface{}{
				"period":         "m5",
				"bar_cnt":        10,
				"submit_on_calc": true,
			},
		},
	}); err != nil {
		t.Fatalf("RunManagedBacktest equity failed: %v", err)
	}
	eqRaw, err := os.ReadFile(eqReplay)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(eqRaw, &rp); err != nil {
		t.Fatal(err)
	}
	if rp.Metric != "equity" || len(rp.Points) != 1 || rp.Points[0][1].(float64) < 100000 {
		t.Fatalf("expected equity metric >= 100000, got %s", string(eqRaw))
	}

	// Empty schedule must fail explicitly
	emptyOut := t.TempDir()
	emptyCfg := filepath.Join(emptyOut, "configbt_gh.json")
	_ = os.WriteFile(emptyCfg, []byte(`{}`), 0o644)
	fbEmpty := porter.NewFakeBackend()
	err = RunManagedBacktest(fbEmpty, nil, GHBacktestSpec{
		OutDir:       emptyOut,
		WTConfigPath: emptyCfg,
		Member: registry.MemberSpec{
			InstanceName: "probe_empty",
			Entrypoint:   "probe",
			Engine:       "cta",
			Instruments:  []string{"SSE.ETF.510300"},
			Parameters:   map[string]interface{}{"period": "m5", "bar_cnt": 10},
		},
	})
	if !errors.Is(err, host.ErrNoEffectiveSchedule) {
		t.Fatalf("expected ErrNoEffectiveSchedule on empty schedule, got %v", err)
	}
}

func TestRunManagedOnlineReadOnly(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	srv := startTestIPCServer(t, "tok-ro", true)
	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")
	go func() {
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if srv.hasEvent("running") {
				_ = os.WriteFile(stopFile, []byte(`{"reason":"test"}`), 0o644)
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		_ = os.WriteFile(stopFile, []byte(`{"reason":"timeout"}`), 0o644)
	}()

	be := newMultiFakeOnlineBackend()
	b1 := makeMinuteBar(20240102, 3401020935, 3.85)
	b2 := makeMinuteBar(20240102, 3401020940, 3.90)
	be.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	be.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
		{Kind: "session_end", TradingDate: 20240102},
	}

	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        false,
		UseAllocation:   false,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-ro",
		Members: []registry.MemberSpec{
			{
				InstanceName: "ro_probe",
				MemberID:     "m_ro",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"period":         "m5",
					"bar_cnt":        10,
					"submit_on_calc": true,
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedOnline read_only failed: %v", err)
	}
	if len(be.SetPosCalls) != 0 {
		t.Fatalf("read_only must not emit native writes, got %+v", be.SetPosCalls)
	}
	for _, wantEvt := range []string{"init_ready", "market", "decision_blocked"} {
		if !srv.hasEvent(wantEvt) {
			t.Fatalf("expected IPC event %q, got %+v", wantEvt, srv.events)
		}
	}
}

func TestRunManagedOnlineMultiMemberAllocation(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	srv := startTestIPCServer(t, "tok-alloc", true)
	srv.mu.Lock()
	srv.allocPos["member_a"] = 200
	srv.allocPos["member_b"] = 0
	srv.mu.Unlock()

	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")

	be := newMultiFakeOnlineBackend()
	b1 := makeMinuteBar(20240102, 3401020935, 3.85)
	b2 := makeMinuteBar(20240102, 3401020940, 3.92)
	be.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	be.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
		{Kind: "session_end", TradingDate: 20240102},
	}

	// Trigger clean stop once both members report a turn.
	go func() {
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			srv.mu.Lock()
			n := len(srv.turnReports)
			srv.mu.Unlock()
			if n >= 2 {
				_ = os.WriteFile(stopFile, []byte(`{"reason":"done"}`), 0o644)
				return
			}
			time.Sleep(15 * time.Millisecond)
		}
		_ = os.WriteFile(stopFile, []byte(`{"reason":"timeout"}`), 0o644)
	}()

	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        true,
		UseAllocation:   true,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-alloc",
		Members: []registry.MemberSpec{
			{
				InstanceName: "inst_a",
				MemberID:     "member_a",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"period":         "m5",
					"bar_cnt":        10,
					"submit_on_calc": true,
				},
			},
			{
				InstanceName: "inst_b",
				MemberID:     "member_b",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"period":         "m5",
					"bar_cnt":        10,
					"submit_on_calc": true,
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedOnline allocation failed: %v", err)
	}
	if len(be.SetPosCalls) != 0 {
		t.Fatalf("allocation mode must intercept writes without calling native SetPosition, got %+v", be.SetPosCalls)
	}
	srv.mu.Lock()
	reports := append([]AllocTurnReport(nil), srv.turnReports...)
	srv.mu.Unlock()
	if len(reports) != 2 {
		t.Fatalf("expected 2 alloc_report_turn calls, got %d: %+v", len(reports), reports)
	}
	seen := map[string]AllocTurnReport{}
	for _, r := range reports {
		seen[r.MemberID] = r
	}
	for _, mid := range []string{"member_a", "member_b"} {
		r, ok := seen[mid]
		if !ok {
			t.Fatalf("missing turn report for %s", mid)
		}
		if !r.MainBarsReady || r.TargetShares == nil || *r.TargetShares != 100 || r.Price != 3.92 {
			t.Fatalf("unexpected report for %s: %+v", mid, r)
		}
	}
	if !srv.hasEvent("init_ready") {
		t.Fatalf("expected init_ready event, got %+v", srv.events)
	}
	if !srv.hasEvent("running") {
		t.Fatalf("expected running event, got %+v", srv.events)
	}
	srv.mu.Lock()
	readyReqs := append([]string(nil), srv.allocReadyReqs...)
	srv.mu.Unlock()
	if len(readyReqs) != 2 {
		t.Fatalf("expected 2 alloc_ready calls, got %+v", readyReqs)
	}

	rawSum, err := os.ReadFile(filepath.Join(privDir, "gh_online_summary.json"))
	if err != nil {
		t.Fatalf("read gh_online_summary.json: %v", err)
	}
	var sum ghOnlineSummary
	if err := json.Unmarshal(rawSum, &sum); err != nil {
		t.Fatal(err)
	}
	if len(sum.Members) != 2 || sum.StopReason != "stop_request_file" {
		t.Fatalf("unexpected summary: %+v", sum)
	}
}

func TestRunManagedOnlineStrictAllowWrite(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	// 1) allow_write returns false -> blocks native write
	srvDeny := startTestIPCServer(t, "tok-deny", false)
	privDeny := t.TempDir()
	wtCfgDeny := filepath.Join(privDeny, "wt.json")
	_ = os.WriteFile(wtCfgDeny, []byte(`{}`), 0o644)
	stopDeny := filepath.Join(privDeny, "stop-request.json")
	go func() {
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if srvDeny.hasEvent("running") {
				_ = os.WriteFile(stopDeny, []byte(`{}`), 0o644)
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		_ = os.WriteFile(stopDeny, []byte(`{"reason":"timeout"}`), 0o644)
	}()

	beDeny := newMultiFakeOnlineBackend()
	b1 := makeMinuteBar(20240102, 3401020935, 3.85)
	b2 := makeMinuteBar(20240102, 3401020940, 3.90)
	beDeny.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	beDeny.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
	}

	err := RunManagedOnline(beDeny, GHOnlineSpec{
		PrivateDir:      privDeny,
		GeneratedDir:    privDeny,
		WTConfigPath:    wtCfgDeny,
		StopRequestFile: stopDeny,
		Writable:        true,
		UseAllocation:   false,
		IPCAddr:         srvDeny.addr(),
		IPCToken:        "tok-deny",
		Members: []registry.MemberSpec{
			{
				InstanceName: "strict_probe",
				MemberID:     "m_strict",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"period":         "m5",
					"bar_cnt":        10,
					"submit_on_calc": true,
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedOnline strict deny failed: %v", err)
	}
	if srvDeny.allowCalls != 1 {
		t.Fatalf("expected 1 allow_write call, got %d", srvDeny.allowCalls)
	}
	if len(beDeny.SetPosCalls) != 0 {
		t.Fatalf("expected 0 native writes when allow_write=false, got %+v", beDeny.SetPosCalls)
	}
	if !srvDeny.hasEvent("decision_blocked") {
		t.Fatalf("expected decision_blocked event, got %+v", srvDeny.events)
	}

	// 2) allow_write returns true -> forwards native write
	srvAllow := startTestIPCServer(t, "tok-allow", true)
	privAllow := t.TempDir()
	wtCfgAllow := filepath.Join(privAllow, "wt.json")
	_ = os.WriteFile(wtCfgAllow, []byte(`{}`), 0o644)
	stopAllow := filepath.Join(privAllow, "stop-request.json")
	go func() {
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if srvAllow.hasEvent("running") {
				_ = os.WriteFile(stopAllow, []byte(`{}`), 0o644)
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		_ = os.WriteFile(stopAllow, []byte(`{"reason":"timeout"}`), 0o644)
	}()

	beAllow := newMultiFakeOnlineBackend()
	beAllow.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	beAllow.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
	}

	err = RunManagedOnline(beAllow, GHOnlineSpec{
		PrivateDir:      privAllow,
		GeneratedDir:    privAllow,
		WTConfigPath:    wtCfgAllow,
		StopRequestFile: stopAllow,
		Writable:        true,
		UseAllocation:   false,
		IPCAddr:         srvAllow.addr(),
		IPCToken:        "tok-allow",
		Members: []registry.MemberSpec{
			{
				InstanceName: "strict_probe_ok",
				MemberID:     "m_strict_ok",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
				Parameters: map[string]interface{}{
					"period":         "m5",
					"bar_cnt":        10,
					"submit_on_calc": true,
				},
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedOnline strict allow failed: %v", err)
	}
	if srvAllow.allowCalls != 1 {
		t.Fatalf("expected 1 allow_write call, got %d", srvAllow.allowCalls)
	}
	if len(beAllow.SetPosCalls) != 1 || beAllow.SetPosCalls[0].Qty != 100 {
		t.Fatalf("expected 1 native write of 100 when allow_write=true, got %+v", beAllow.SetPosCalls)
	}
	if !srvAllow.hasEvent("decision_submitted") {
		t.Fatalf("expected decision_submitted event, got %+v", srvAllow.events)
	}
}

func TestDialLoopbackRejection(t *testing.T) {
	for _, bad := range []string{
		"192.168.1.10:9000",
		"10.0.0.1:9000",
		"example.com:9000",
		"invalid-no-port",
	} {
		if _, err := Dial(bad, "tok"); err == nil {
			t.Fatalf("expected Dial(%q) to reject non-loopback address", bad)
		}
	}
	srv := startTestIPCServer(t, "tok-loop", true)
	c, err := Dial(srv.addr(), "tok-loop")
	if err != nil {
		t.Fatalf("expected loopback Dial(%q) to succeed: %v", srv.addr(), err)
	}
	_ = c.Close()

	_, port, _ := net.SplitHostPort(srv.addr())
	if _, err := Dial("localhost:"+port, "tok-loop"); err == nil {
		t.Fatal("expected localhost hostname Dial to be rejected in favor of strict loopback IP")
	}
	c2, err := Dial("127.0.0.1:"+port, "tok-loop")
	if err != nil {
		t.Fatalf("expected 127.0.0.1 Dial to succeed: %v", err)
	}
	_ = c2.Close()
}

func TestIPCIsClosedNonBlockingDuringBeforeRun(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	inBeforeRun := make(chan struct{})
	releaseResp := make(chan struct{})
	go func() {
		conn, aerr := ln.Accept()
		if aerr != nil {
			return
		}
		defer conn.Close()
		sc := bufio.NewScanner(conn)
		if sc.Scan() {
			close(inBeforeRun)
			<-releaseResp
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))
		}
	}()

	c, err := Dial(ln.Addr().String(), "tok-nb")
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	errCh := make(chan error, 1)
	go func() {
		errCh <- c.BeforeRun(1)
	}()

	<-inBeforeRun
	start := time.Now()
	closed := c.IsClosed()
	elapsed := time.Since(start)
	if closed {
		t.Fatal("expected IsClosed() to return false while BeforeRun is in flight")
	}
	if elapsed >= 100*time.Millisecond {
		t.Fatalf("expected IsClosed() to return immediately via TryLock, took %v", elapsed)
	}

	close(releaseResp)
	if err := <-errCh; err != nil {
		t.Fatalf("BeforeRun failed: %v", err)
	}
}

func TestIPCNotifyEventClampingAndOversizedReject(t *testing.T) {
	srv := startTestIPCServer(t, "tok-clamp", true)
	c, err := Dial(srv.addr(), "tok-clamp")
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()

	// Build a multi-byte UTF-8 detail (3-byte CJK runes) that crosses the limit.
	const suffix = "...[truncated]"
	prefixLen := maxIPCDetailBytes - len(suffix) - 1
	detail := strings.Repeat("a", prefixLen) + strings.Repeat("中", 100)
	if err := c.NotifyEvent("err_detail", detail); err != nil {
		t.Fatalf("NotifyEvent failed: %v", err)
	}
	srv.mu.Lock()
	if len(srv.events) != 1 {
		srv.mu.Unlock()
		t.Fatalf("expected 1 event, got %d", len(srv.events))
	}
	gotDetail := srv.events[0].Detail
	srv.mu.Unlock()

	if len(gotDetail) > maxIPCDetailBytes {
		t.Fatalf("expected clamped detail <= %d bytes, got %d", maxIPCDetailBytes, len(gotDetail))
	}
	if !strings.HasSuffix(gotDetail, suffix) {
		t.Fatalf("expected suffix %q on clamped detail", suffix)
	}
	if !utf8.ValidString(gotDetail) {
		t.Fatal("expected clamped detail to remain valid UTF-8")
	}

	// Verify oversized payload is rejected client-side without writing to socket.
	var writeCount atomic.Int32
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() {
		conn, aerr := ln.Accept()
		if aerr != nil {
			return
		}
		defer conn.Close()
		buf := make([]byte, 64)
		for {
			n, rerr := conn.Read(buf)
			if n > 0 {
				writeCount.Add(int32(n))
			}
			if rerr != nil {
				return
			}
		}
	}()
	c2, err := Dial(ln.Addr().String(), "tok-big")
	if err != nil {
		t.Fatal(err)
	}
	defer c2.Close()

	huge := map[string]string{"blob": strings.Repeat("x", maxIPCMessageBytes+10)}
	if err := c2.roundTripWithTimeout(huge, nil, ipcTimeout); err == nil {
		t.Fatal("expected oversized payload to be rejected")
	}
	time.Sleep(20 * time.Millisecond)
	if writeCount.Load() != 0 {
		t.Fatalf("expected 0 bytes written to socket for oversized payload, got %d", writeCount.Load())
	}

	// Verify readLineBounded rejects responses exceeding maxIPCMessageBytes.
	oversizedResp := append(bytes.Repeat([]byte("a"), maxIPCMessageBytes+1), '\n')
	if _, err := readLineBounded(bufio.NewReader(bytes.NewReader(oversizedResp)), maxIPCMessageBytes); err == nil {
		t.Fatal("expected readLineBounded to reject response > 512 KiB")
	}
	exactResp := append(bytes.Repeat([]byte("b"), maxIPCMessageBytes-1), '\n')
	got, err := readLineBounded(bufio.NewReader(bytes.NewReader(exactResp)), maxIPCMessageBytes)
	if err != nil || len(got) != maxIPCMessageBytes {
		t.Fatalf("expected exact maxIPCMessageBytes response to succeed, got len=%d err=%v", len(got), err)
	}

	// Verify IPC client rejects oversized response and marks itself closed.
	lnResp, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer lnResp.Close()
	go func() {
		conn, aerr := lnResp.Accept()
		if aerr != nil {
			return
		}
		defer conn.Close()
		sc := bufio.NewScanner(conn)
		if sc.Scan() {
			_, _ = conn.Write(bytes.Repeat([]byte("z"), maxIPCMessageBytes+64))
			_, _ = conn.Write([]byte{'\n'})
		}
	}()
	c3, err := Dial(lnResp.Addr().String(), "tok-oversized-resp")
	if err != nil {
		t.Fatal(err)
	}
	defer c3.Close()
	if err := c3.NotifyEvent("ping", "ok"); err == nil {
		t.Fatal("expected NotifyEvent to reject oversized IPC response")
	}
	if !c3.IsClosed() {
		t.Fatal("expected IPC client to be marked closed after oversized response")
	}
}

func TestFormatCTAStamp(t *testing.T) {
	if got := formatCTAStamp(0, 0, true); got != "" {
		t.Fatalf("expected empty stamp for date=0, got %q", got)
	}
	if got := formatCTAStamp(20240102, 0, true); got != "20240102" {
		t.Fatalf("expected daily stamp 20240102, got %q", got)
	}
	if got := formatCTAStamp(20240102, 1500, true); got != "20240102" {
		t.Fatalf("expected daily stamp 20240102 even with time, got %q", got)
	}
	if got := formatCTAStamp(20240102, 0, false); got != "202401020000" {
		t.Fatalf("expected intraday midnight stamp 202401020000, got %q", got)
	}
	if got := formatCTAStamp(20240102, 935, false); got != "202401020935" {
		t.Fatalf("expected intraday stamp 202401020935, got %q", got)
	}
}

func TestReplayProgressTrackerDecimationFullSpan(t *testing.T) {
	rpPath := filepath.Join(t.TempDir(), "replay-decim.json")
	tr := newReplayProgressTracker(rpPath, "job-decim", "net")
	for i := 0; i < 500; i++ {
		stamp := fmt.Sprintf("2024%08d", i)
		tr.add(stamp, float64(i))
	}
	tr.flush()

	raw, err := os.ReadFile(rpPath)
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Points [][]interface{} `json:"points"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if len(doc.Points) != 300 {
		t.Fatalf("expected 300 decimated points, got %d", len(doc.Points))
	}
	if doc.Points[0][0] != "202400000000" || doc.Points[0][1].(float64) != 0 {
		t.Fatalf("expected first point retained, got %v", doc.Points[0])
	}
	if doc.Points[299][0] != "202400000499" || doc.Points[299][1].(float64) != 499 {
		t.Fatalf("expected last point retained, got %v", doc.Points[299])
	}
	for i := 1; i < len(doc.Points); i++ {
		prev := doc.Points[i-1][0].(string)
		cur := doc.Points[i][0].(string)
		if cur <= prev {
			t.Fatalf("expected strictly increasing stamps at %d: %s <= %s", i, cur, prev)
		}
	}
}

func TestHFTTurnMailboxPanicRecovery(t *testing.T) {
	droppedCount := 0
	mb := hftTurnMailbox{
		onDropped: func(n int) {
			droppedCount += n
		},
	}
	panicked := false
	queuedRan := false
	func() {
		defer func() {
			if recover() != nil {
				panicked = true
			}
		}()
		mb.run(func() {
			// Enqueue two callbacks while inTurn is true.
			mb.run(func() { queuedRan = true })
			mb.run(func() { queuedRan = true })
			panic("boom")
		})
	}()
	if !panicked {
		t.Fatal("expected panic to propagate out of mailbox.run")
	}
	if queuedRan {
		t.Fatal("expected queued callback to be cleared on panic")
	}
	if droppedCount != 2 {
		t.Fatalf("expected onDropped(2), got %d", droppedCount)
	}
	afterRan := false
	mb.run(func() {
		afterRan = true
	})
	if !afterRan {
		t.Fatal("expected mailbox to recover inTurn so subsequent callback runs")
	}
}

func TestValidateManagedWTConfig(t *testing.T) {
	dir := t.TempDir()
	writeCfg := func(name, content string) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
			t.Fatal(err)
		}
		return p
	}

	// Live broker rejected
	ctpCfg := writeCfg("ctp.json", `{"traders":[{"module":"TraderCTP"}]}`)
	if err := validateManagedWTConfig(ctpCfg, dir, "", GHOnlineSpec{Writable: true}); err == nil {
		t.Fatal("expected TraderCTP to be rejected")
	}

	// Allocation mode rejects non-empty traders or executers
	mockerCfg := writeCfg("mocker.json", `{"traders":[{"module":"TraderMocker"}]}`)
	if err := validateManagedWTConfig(mockerCfg, dir, "", GHOnlineSpec{Writable: true, UseAllocation: true}); err == nil {
		t.Fatal("expected non-empty traders to be rejected in allocation mode")
	}
	execCfg := writeCfg("exec.json", `{"executers":[{"id":"exec1"}]}`)
	if err := validateManagedWTConfig(execCfg, dir, "", GHOnlineSpec{Writable: true, UseAllocation: true}); err == nil {
		t.Fatal("expected non-empty executers to be rejected in allocation mode")
	}

	// Read-only rejects executers and TraderQmtProxy with writes_enabled=true
	if err := validateManagedWTConfig(execCfg, dir, "", GHOnlineSpec{Writable: false}); err == nil {
		t.Fatal("expected executers to be rejected in read-only mode")
	}
	qmtWritableCfg := writeCfg("qmt_w.json", `{"traders":[{"module":"TraderQmtProxy","writes_enabled":true}]}`)
	if err := validateManagedWTConfig(qmtWritableCfg, dir, "", GHOnlineSpec{Writable: false}); err == nil {
		t.Fatal("expected TraderQmtProxy writes_enabled=true to be rejected in read-only mode")
	}
	qmtROCfg := writeCfg("qmt_ro.json", `{"traders":[{"module":"TraderQmtProxy","writes_enabled":false}]}`)
	if err := validateManagedWTConfig(qmtROCfg, dir, "", GHOnlineSpec{Writable: false}); err != nil {
		t.Fatalf("expected TraderQmtProxy writes_enabled=false in read-only mode to pass: %v", err)
	}

	// Writable non-alloc with TraderQmtProxy requires TraderCheckLib and RunID
	if err := validateManagedWTConfig(qmtWritableCfg, dir, "", GHOnlineSpec{Writable: true}); err == nil {
		t.Fatal("expected unchecked TraderQmtProxy in writable mode to be rejected")
	}
	expectedLib := expectedTraderLibName()
	privTradersDir := filepath.Join(dir, "traders")
	if err := os.MkdirAll(privTradersDir, 0o755); err != nil {
		t.Fatal(err)
	}
	privLibPath := filepath.Join(privTradersDir, expectedLib)
	if err := os.WriteFile(privLibPath, []byte("fake"), 0o644); err != nil {
		t.Fatal(err)
	}
	// Wrong filename rejected
	wrongNameLib := filepath.Join(dir, "libOtherTrader.so")
	if err := os.WriteFile(wrongNameLib, []byte("fake"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := validateManagedWTConfig(qmtWritableCfg, dir, wrongNameLib, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: wrongNameLib,
		RunID:          "run-1",
	}); err == nil {
		t.Fatal("expected wrong trader_check_lib filename to be rejected")
	}
	// Mismatched path vs private_dir/traders/<lib> rejected
	otherDir := t.TempDir()
	otherLib := filepath.Join(otherDir, expectedLib)
	if err := os.WriteFile(otherLib, []byte("fake"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := validateManagedWTConfig(qmtWritableCfg, dir, otherLib, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: otherLib,
		RunID:          "run-1",
	}); err == nil {
		t.Fatal("expected mismatched trader_check_lib path vs private_dir/traders to be rejected")
	}
	// Matching private lib accepted
	if err := validateManagedWTConfig(qmtWritableCfg, dir, privLibPath, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: privLibPath,
		RunID:          "run-1",
	}); err != nil {
		t.Fatalf("expected checked TraderQmtProxy with matching private lib to pass: %v", err)
	}
	// Missing private traders/<lib> must be rejected (no silent pass)
	emptyPrivDir := t.TempDir()
	if err := validateManagedWTConfig(qmtWritableCfg, emptyPrivDir, privLibPath, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: privLibPath,
		RunID:          "run-1",
	}); err == nil {
		t.Fatal("expected missing private traders lib to be rejected")
	}
	// Explicit path in wt.json traders[].module: matching passes, mismatched fails
	explicitMatchCfg := writeCfg("qmt_explicit_match.json", fmt.Sprintf(`{"traders":[{"module":%q,"writes_enabled":true}]}`, privLibPath))
	if err := validateManagedWTConfig(explicitMatchCfg, emptyPrivDir, privLibPath, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: privLibPath,
		RunID:          "run-1",
	}); err != nil {
		t.Fatalf("expected explicit matching TraderQmtProxy path to pass: %v", err)
	}
	explicitMismatchCfg := writeCfg("qmt_explicit_mismatch.json", fmt.Sprintf(`{"traders":[{"module":%q,"writes_enabled":true}]}`, otherLib))
	if err := validateManagedWTConfig(explicitMismatchCfg, emptyPrivDir, privLibPath, GHOnlineSpec{
		Writable:       true,
		TraderCheckLib: privLibPath,
		RunID:          "run-1",
	}); err == nil {
		t.Fatal("expected explicit mismatched TraderQmtProxy path to be rejected")
	}
	if err := validateManagedWTConfig(mockerCfg, dir, "", GHOnlineSpec{Writable: true}); err != nil {
		t.Fatalf("expected TraderMocker in writable mode to pass: %v", err)
	}
}

func TestReplayProgressTrackerDeduplication(t *testing.T) {
	rpPath := filepath.Join(t.TempDir(), "replay-progress.json")
	tr := newReplayProgressTracker(rpPath, "job-dedup", "net")
	tr.add("202401020935", 10.0)
	tr.add("202401020930", 99.0) // out-of-order older stamp dropped
	tr.add("202401020935", 12.5) // equal stamp overwrites
	tr.add("202401020940", 15.0) // newer stamp appends
	tr.flush()

	raw, err := os.ReadFile(rpPath)
	if err != nil {
		t.Fatal(err)
	}
	var doc struct {
		Job    string          `json:"job"`
		Metric string          `json:"metric"`
		Points [][]interface{} `json:"points"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatal(err)
	}
	if doc.Metric != "net" || len(doc.Points) != 2 {
		t.Fatalf("unexpected points: %s", string(raw))
	}
	if doc.Points[0][0] != "202401020935" || doc.Points[0][1].(float64) != 12.5 {
		t.Fatalf("expected overwritten point [202401020935, 12.5], got %v", doc.Points[0])
	}
	if doc.Points[1][0] != "202401020940" || doc.Points[1][1].(float64) != 15.0 {
		t.Fatalf("expected appended point [202401020940, 15.0], got %v", doc.Points[1])
	}
}

type testAllocEnterLongStrategy struct {
	name string
	code string
}

func (s *testAllocEnterLongStrategy) Name() string { return s.name }
func (s *testAllocEnterLongStrategy) OnInit(ctx cta.Context) error {
	_, err := ctx.RegisterMainBars(s.code, "m5", 10)
	return err
}
func (s *testAllocEnterLongStrategy) OnSessionBegin(cta.Context, uint32) error { return nil }
func (s *testAllocEnterLongStrategy) OnSessionEnd(cta.Context, uint32) error   { return nil }
func (s *testAllocEnterLongStrategy) OnBar(cta.Context, cta.SeriesKey, cta.Bar) error {
	return nil
}
func (s *testAllocEnterLongStrategy) OnCalculate(ctx cta.Context, _ uint32, _ uint32) error {
	return ctx.EnterLong(s.code, 100, "", 0, 0)
}

func TestAllocModeGetPositionErrorAbortsWithoutTargetZero(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	registry.RegisterCTA("test_alloc_enter_long", "test strategy", func(spec registry.MemberSpec) (cta.Strategy, error) {
		return &testAllocEnterLongStrategy{
			name: spec.InstanceName,
			code: registry.PrimaryCode(spec),
		}, nil
	})

	srv := startTestIPCServer(t, "tok-poserr", true)
	srv.mu.Lock()
	srv.allocPosErr = true
	srv.mu.Unlock()

	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")

	be := newMultiFakeOnlineBackend()
	b1 := makeMinuteBar(20240102, 3401020935, 3.85)
	b2 := makeMinuteBar(20240102, 3401020940, 3.92)
	be.Bars["SSE.ETF.510300#m5"] = []cta.Bar{b1}
	be.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "bar", StdCode: "SSE.ETF.510300", Period: "m5", Bar: b2},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
	}

	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        true,
		UseAllocation:   true,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-poserr",
		Members: []registry.MemberSpec{
			{
				InstanceName: "inst_err",
				MemberID:     "m_err",
				Entrypoint:   "test_alloc_enter_long",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
			},
		},
	})
	if err == nil {
		t.Fatal("expected error when alloc_position fails")
	}
	srv.mu.Lock()
	reports := append([]AllocTurnReport(nil), srv.turnReports...)
	srv.mu.Unlock()
	if len(reports) != 0 {
		t.Fatalf("expected 0 turn reports when GetPosition fails, got %+v", reports)
	}
}

func TestRunManagedOnlineStopFileBeforeRunPorter(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	srv := startTestIPCServer(t, "tok-prestop", true)
	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")
	_ = os.WriteFile(stopFile, []byte(`{"reason":"pre"}`), 0o644)

	be := newMultiFakeOnlineBackend()
	be.Events = []porter.FakeEvent{
		{Kind: "session_begin", TradingDate: 20240102},
		{Kind: "calc", CurDate: 20240102, CurTime: 940},
	}

	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        false,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-prestop",
		Members: []registry.MemberSpec{
			{
				InstanceName: "prestop_probe",
				MemberID:     "m_prestop",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
			},
		},
	})
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if srv.hasEvent("running") {
		t.Fatal("RunPorter should not run when stop-request file already exists")
	}
	rawSum, err := os.ReadFile(filepath.Join(privDir, "gh_online_summary.json"))
	if err != nil {
		t.Fatal(err)
	}
	var sum ghOnlineSummary
	if err := json.Unmarshal(rawSum, &sum); err != nil {
		t.Fatal(err)
	}
	if sum.StopReason != "stop_request_file" {
		t.Fatalf("expected stop_reason=stop_request_file, got %q", sum.StopReason)
	}
}

func TestRunManagedOnlineAllocationRejectsEmptyPrimaryCode(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	registry.RegisterCTA("test_alloc_no_code", "test strategy without required instrument", func(spec registry.MemberSpec) (cta.Strategy, error) {
		return &testAllocEnterLongStrategy{
			name: spec.InstanceName,
			code: "",
		}, nil
	})

	srv := startTestIPCServer(t, "tok-alloc-empty-code", true)
	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")

	be := newMultiFakeOnlineBackend()
	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        true,
		UseAllocation:   true,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-alloc-empty-code",
		Members: []registry.MemberSpec{
			{
				InstanceName: "alloc_empty",
				MemberID:     "m_empty",
				Entrypoint:   "test_alloc_no_code",
				Engine:       "cta",
				Instruments:  nil,
			},
		},
	})
	if err == nil || !strings.Contains(err.Error(), "primary instrument code") {
		t.Fatalf("expected error requiring primary instrument code, got %v", err)
	}
}

func TestRunManagedOnlineStopFileInterruptsBeforeRun(t *testing.T) {
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	inBeforeRun := make(chan struct{})
	srvDone := make(chan struct{})
	defer close(srvDone)
	go func() {
		conn, aerr := ln.Accept()
		if aerr != nil {
			return
		}
		defer conn.Close()
		sc := bufio.NewScanner(conn)
		for sc.Scan() {
			var req map[string]interface{}
			_ = json.Unmarshal(sc.Bytes(), &req)
			if op, _ := req["op"].(string); op == "before_run" {
				close(inBeforeRun)
				<-srvDone
				return
			}
			_, _ = conn.Write([]byte("{\"ok\":true}\n"))
		}
	}()

	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")

	go func() {
		<-inBeforeRun
		_ = os.WriteFile(stopFile, []byte(`{"reason":"interrupt"}`), 0o644)
	}()

	be := newMultiFakeOnlineBackend()
	start := time.Now()
	err = RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        false,
		IPCAddr:         ln.Addr().String(),
		IPCToken:        "tok-br-int",
		Members: []registry.MemberSpec{
			{
				InstanceName: "br_int_probe",
				MemberID:     "m_br_int",
				Entrypoint:   "probe",
				Engine:       "cta",
				Instruments:  []string{"SSE.ETF.510300"},
			},
		},
	})
	elapsed := time.Since(start)
	if err != nil {
		t.Fatalf("expected clean exit on stop-file during BeforeRun, got %v", err)
	}
	if elapsed > 2*time.Second {
		t.Fatalf("expected BeforeRun to be interrupted quickly, took %v", elapsed)
	}
	rawSum, err := os.ReadFile(filepath.Join(privDir, "gh_online_summary.json"))
	if err != nil {
		t.Fatal(err)
	}
	var sum ghOnlineSummary
	if err := json.Unmarshal(rawSum, &sum); err != nil {
		t.Fatal(err)
	}
	if sum.StopReason != "stop_request_file" {
		t.Fatalf("expected stop_reason=stop_request_file, got %q", sum.StopReason)
	}
}

type concurrentHFTFakeBackend struct {
	*multiFakeOnlineBackend
}

func (c *concurrentHFTFakeBackend) RunPorter(async bool) error {
	c.mu.Lock()
	handles := append([]uint64(nil), c.handles...)
	cb := c.cb
	c.mu.Unlock()

	for _, h := range handles {
		if cb.OnInit != nil {
			cb.OnInit(h)
		}
	}
	var wg sync.WaitGroup
	for g := 0; g < 4; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for _, h := range handles {
				for i := 0; i < 20; i++ {
					if cb.OnTick != nil {
						cb.OnTick(h, "SSE.ETF.510300", cta.Tick{ActionDate: 20240102, ActionTime: 93000000, Price: 3.9})
					}
					if cb.OnHftOrder != nil {
						cb.OnHftOrder(h, uint32(i+1), "SSE.ETF.510300", true, 100, 0, 3.9, false, "")
					}
				}
			}
		}(g)
	}
	wg.Wait()
	return nil
}

type testRaceHFTStrategy struct {
	name   string
	active atomic.Int32
	calls  atomic.Int32
	raced  atomic.Bool
}

func (s *testRaceHFTStrategy) Name() string { return s.name }
func (s *testRaceHFTStrategy) enter() {
	if s.active.Add(1) != 1 {
		s.raced.Store(true)
	}
	s.calls.Add(1)
}
func (s *testRaceHFTStrategy) leave() { s.active.Add(-1) }
func (s *testRaceHFTStrategy) OnInit(ctx hft.Context) error {
	s.enter()
	defer s.leave()
	return ctx.SubTicks("SSE.ETF.510300")
}
func (s *testRaceHFTStrategy) OnSessionBegin(hft.Context, uint32) error { s.enter(); s.leave(); return nil }
func (s *testRaceHFTStrategy) OnSessionEnd(hft.Context, uint32) error   { s.enter(); s.leave(); return nil }
func (s *testRaceHFTStrategy) OnTick(hft.Context, string, cta.Tick) error {
	s.enter()
	defer s.leave()
	return nil
}
func (s *testRaceHFTStrategy) OnBar(hft.Context, string, string, cta.Bar) error {
	s.enter()
	s.leave()
	return nil
}
func (s *testRaceHFTStrategy) OnChannelReady(hft.Context, string) error { s.enter(); s.leave(); return nil }
func (s *testRaceHFTStrategy) OnChannelLost(hft.Context, string) error  { s.enter(); s.leave(); return nil }
func (s *testRaceHFTStrategy) OnEntrust(hft.Context, uint32, string, bool, string, string) error {
	s.enter()
	s.leave()
	return nil
}
func (s *testRaceHFTStrategy) OnOrder(hft.Context, uint32, string, bool, float64, float64, float64, bool, string) error {
	s.enter()
	defer s.leave()
	return nil
}
func (s *testRaceHFTStrategy) OnTrade(hft.Context, uint32, string, bool, float64, float64, string) error {
	s.enter()
	s.leave()
	return nil
}

func TestHFTTurnMailboxSerialization(t *testing.T) {
	// Direct mailbox concurrency test
	var mb hftTurnMailbox
	var active atomic.Int32
	var total atomic.Int32
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 50; i++ {
				mb.run(func() {
					if active.Add(1) != 1 {
						t.Errorf("concurrent execution inside hftTurnMailbox")
					}
					total.Add(1)
					active.Add(-1)
				})
			}
		}()
	}
	wg.Wait()
	if total.Load() != 400 {
		t.Fatalf("expected 400 mailbox executions, got %d", total.Load())
	}

	// End-to-end HFT RunManagedOnline with concurrent callbacks
	origWD, _ := os.Getwd()
	t.Cleanup(func() { _ = os.Chdir(origWD) })

	strat := &testRaceHFTStrategy{name: "hft_race_test"}
	registry.RegisterHFT("test_hft_race", "race check", func(spec registry.MemberSpec) (hft.Strategy, error) {
		return strat, nil
	})

	srv := startTestIPCServer(t, "tok-hft-race", true)
	privDir := t.TempDir()
	wtCfg := filepath.Join(privDir, "wt.json")
	_ = os.WriteFile(wtCfg, []byte(`{}`), 0o644)
	stopFile := filepath.Join(privDir, "stop-request.json")

	go func() {
		deadline := time.Now().Add(3 * time.Second)
		for time.Now().Before(deadline) {
			if strat.calls.Load() >= 161 {
				_ = os.WriteFile(stopFile, []byte(`{"reason":"done"}`), 0o644)
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
		_ = os.WriteFile(stopFile, []byte(`{"reason":"timeout"}`), 0o644)
	}()

	be := &concurrentHFTFakeBackend{multiFakeOnlineBackend: newMultiFakeOnlineBackend()}
	err := RunManagedOnline(be, GHOnlineSpec{
		PrivateDir:      privDir,
		GeneratedDir:    privDir,
		WTConfigPath:    wtCfg,
		StopRequestFile: stopFile,
		Writable:        false,
		IPCAddr:         srv.addr(),
		IPCToken:        "tok-hft-race",
		Members: []registry.MemberSpec{
			{
				InstanceName: "hft_race_1",
				MemberID:     "hft_m1",
				Entrypoint:   "test_hft_race",
				Engine:       "hft",
				Instruments:  []string{"SSE.ETF.510300"},
			},
		},
	})
	if err != nil {
		t.Fatalf("RunManagedOnline HFT failed: %v", err)
	}
	if strat.raced.Load() {
		t.Fatal("detected concurrent entry into HFT strategy callbacks")
	}
	if !srv.hasEvent("running") {
		t.Fatal("expected running event for HFT online host")
	}
}
