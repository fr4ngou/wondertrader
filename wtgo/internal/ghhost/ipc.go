package ghhost

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"
)

const (
	ipcTimeout          = 5 * time.Second
	ipcEventTimeout     = 3 * time.Second
	ipcAllocTurnTimeout = 10 * time.Second
	ipcBeforeRunTimeout = 25 * time.Second
	maxIPCMessageBytes  = 512 * 1024
	maxIPCDetailBytes   = 64 * 1024
)

func readLineBounded(r *bufio.Reader, maxBytes int) ([]byte, error) {
	if maxBytes <= 0 {
		return nil, fmt.Errorf("invalid max ipc response size %d", maxBytes)
	}
	var out []byte
	for {
		chunk, err := r.ReadSlice('\n')
		if len(out)+len(chunk) > maxBytes {
			return nil, fmt.Errorf("ipc response size exceeds max %d bytes", maxBytes)
		}
		out = append(out, chunk...)
		if err == nil {
			return out, nil
		}
		if !errors.Is(err, bufio.ErrBufferFull) {
			return nil, err
		}
	}
}

func truncateIPCDetail(s string) string {
	if len(s) <= maxIPCDetailBytes {
		return s
	}
	const suffix = "...[truncated]"
	cut := maxIPCDetailBytes - len(suffix)
	for cut > 0 && !utf8.RuneStart(s[cut]) {
		cut--
	}
	return s[:cut] + suffix
}

// AllocTurnReport carries one CTA calculation turn's allocation decision to the supervisor.
type AllocTurnReport struct {
	MemberID      string  `json:"member_id"`
	TradingDay    uint32  `json:"trading_day"`
	WTTime        uint32  `json:"wt_time"`
	BarLabel      uint64  `json:"bar_label"`
	Price         float64 `json:"price"`
	TargetShares  *int    `json:"target_shares"`
	MainBarsReady bool    `json:"main_bars_ready"`
}

// IPCClient is a thread-safe loopback TCP JSON-lines client for Guanheng online supervision.
type IPCClient struct {
	mu     sync.Mutex
	connMu sync.Mutex
	conn   net.Conn
	reader *bufio.Reader
	token  string
	closed atomic.Bool
}

type ipcBaseResp struct {
	OK    bool   `json:"ok"`
	Error string `json:"error,omitempty"`
}

type ipcAllowWriteResp struct {
	OK    bool   `json:"ok"`
	Allow bool   `json:"allow"`
	Error string `json:"error,omitempty"`
}

type ipcAllocPosResp struct {
	OK     bool    `json:"ok"`
	Shares float64 `json:"shares"`
	Error  string  `json:"error,omitempty"`
}

// Dial connects to the Guanheng loopback IPC server at addr using bearer token.
func Dial(addr, token string) (*IPCClient, error) {
	if addr == "" {
		return nil, errors.New("empty ipc address")
	}
	if token == "" {
		return nil, errors.New("empty ipc token")
	}
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, fmt.Errorf("invalid ipc address %q: %w", addr, err)
	}
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return nil, fmt.Errorf("ipc address %q must use loopback IP (127.0.0.1 or ::1)", addr)
	}
	conn, err := net.DialTimeout("tcp", addr, ipcTimeout)
	if err != nil {
		return nil, fmt.Errorf("dial ipc %s: %w", addr, err)
	}
	return &IPCClient{
		conn:   conn,
		reader: bufio.NewReader(conn),
		token:  token,
	}, nil
}

func (c *IPCClient) currentConn() net.Conn {
	c.connMu.Lock()
	conn := c.conn
	c.connMu.Unlock()
	return conn
}

func (c *IPCClient) closeConn() error {
	c.closed.Store(true)
	c.connMu.Lock()
	conn := c.conn
	c.conn = nil
	c.connMu.Unlock()
	if conn == nil {
		return nil
	}
	return conn.Close()
}

// Close closes the underlying IPC socket.
func (c *IPCClient) Close() error {
	if c == nil {
		return nil
	}
	return c.closeConn()
}

// IsClosed reports whether the IPC connection has been closed or disconnected by peer.
func (c *IPCClient) IsClosed() bool {
	if c == nil || c.closed.Load() {
		return true
	}
	if !c.mu.TryLock() {
		return false
	}
	defer c.mu.Unlock()
	conn := c.currentConn()
	if c.closed.Load() || conn == nil {
		return true
	}
	if c.reader.Buffered() > 0 {
		return false
	}
	_ = conn.SetReadDeadline(time.Now().Add(2 * time.Millisecond))
	_, err := c.reader.Peek(1)
	_ = conn.SetReadDeadline(time.Time{})
	if err == nil {
		return false
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		return false
	}
	c.closed.Store(true)
	return true
}

func (c *IPCClient) roundTrip(req interface{}, resp interface{}) error {
	return c.roundTripWithTimeout(req, resp, ipcTimeout)
}

func (c *IPCClient) roundTripWithTimeout(req interface{}, resp interface{}, timeout time.Duration) error {
	if c == nil || c.closed.Load() {
		return errors.New("ipc client closed")
	}
	payload, err := json.Marshal(req)
	if err != nil {
		return err
	}
	payload = append(payload, '\n')
	if len(payload) > maxIPCMessageBytes {
		return fmt.Errorf("ipc payload size %d exceeds max %d bytes", len(payload), maxIPCMessageBytes)
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	conn := c.currentConn()
	if c.closed.Load() || conn == nil {
		return errors.New("ipc client closed")
	}
	if timeout <= 0 {
		timeout = ipcTimeout
	}
	if err := conn.SetDeadline(time.Now().Add(timeout)); err != nil {
		_ = c.closeConn()
		return err
	}
	defer func() {
		if cur := c.currentConn(); cur != nil {
			_ = cur.SetDeadline(time.Time{})
		}
	}()

	if _, err := conn.Write(payload); err != nil {
		_ = c.closeConn()
		return err
	}
	line, err := readLineBounded(c.reader, maxIPCMessageBytes)
	if err != nil {
		_ = c.closeConn()
		return err
	}
	if resp != nil {
		if err := json.Unmarshal(line, resp); err != nil {
			return fmt.Errorf("decode ipc response: %w", err)
		}
	}
	return nil
}

// BeforeRun performs the synchronous pre-RunPorter handshake so the parent supervisor
// can validate the trader channel and commit strict writer baseline before execution starts.
func (c *IPCClient) BeforeRun(traderState int) error {
	req := struct {
		Token       string `json:"token"`
		Op          string `json:"op"`
		TraderState int    `json:"trader_state"`
	}{
		Token:       c.token,
		Op:          "before_run",
		TraderState: traderState,
	}
	var resp ipcBaseResp
	if err := c.roundTripWithTimeout(req, &resp, ipcBeforeRunTimeout); err != nil {
		return err
	}
	if !resp.OK {
		return fmt.Errorf("ipc before_run rejected: %s", resp.Error)
	}
	return nil
}

// NotifyEvent sends an event notification to the supervisor.
func (c *IPCClient) NotifyEvent(event, detail string) error {
	detail = truncateIPCDetail(detail)
	req := struct {
		Token  string `json:"token"`
		Op     string `json:"op"`
		Event  string `json:"event"`
		Detail string `json:"detail"`
	}{
		Token:  c.token,
		Op:     "event",
		Event:  event,
		Detail: detail,
	}
	var resp ipcBaseResp
	if err := c.roundTripWithTimeout(req, &resp, ipcEventTimeout); err != nil {
		return err
	}
	if !resp.OK {
		return fmt.Errorf("ipc event %q rejected: %s", event, resp.Error)
	}
	return nil
}

func (c *IPCClient) allowWrite(traderState *int) (bool, error) {
	req := struct {
		Token       string `json:"token"`
		Op          string `json:"op"`
		TraderState *int   `json:"trader_state,omitempty"`
	}{
		Token:       c.token,
		Op:          "allow_write",
		TraderState: traderState,
	}
	var resp ipcAllowWriteResp
	if err := c.roundTrip(req, &resp); err != nil {
		return false, err
	}
	if !resp.OK {
		return false, fmt.Errorf("ipc allow_write rejected: %s", resp.Error)
	}
	return resp.Allow, nil
}

// AllowWrite queries the supervisor's write gate.
func (c *IPCClient) AllowWrite() (bool, error) {
	return c.allowWrite(nil)
}

// AllowWriteWithState queries the supervisor's write gate while reporting the current trader_state.
func (c *IPCClient) AllowWriteWithState(state int) (bool, error) {
	return c.allowWrite(&state)
}

// AllocReady notifies the allocation coordinator that a member's main bars are ready.
func (c *IPCClient) AllocReady(memberID string) error {
	req := struct {
		Token    string `json:"token"`
		Op       string `json:"op"`
		MemberID string `json:"member_id"`
	}{
		Token:    c.token,
		Op:       "alloc_ready",
		MemberID: memberID,
	}
	var resp ipcBaseResp
	if err := c.roundTrip(req, &resp); err != nil {
		return err
	}
	if !resp.OK {
		return fmt.Errorf("ipc alloc_ready rejected: %s", resp.Error)
	}
	return nil
}

// AllocPosition queries a member's virtual position in allocation mode.
func (c *IPCClient) AllocPosition(memberID, stdCode string) (float64, error) {
	req := struct {
		Token    string `json:"token"`
		Op       string `json:"op"`
		MemberID string `json:"member_id"`
		Code     string `json:"code"`
	}{
		Token:    c.token,
		Op:       "alloc_position",
		MemberID: memberID,
		Code:     stdCode,
	}
	var resp ipcAllocPosResp
	if err := c.roundTrip(req, &resp); err != nil {
		return 0, err
	}
	if !resp.OK {
		return 0, fmt.Errorf("ipc alloc_position rejected: %s", resp.Error)
	}
	return resp.Shares, nil
}

// AllocReportTurn reports a member's completed calculation turn to the allocation coordinator.
func (c *IPCClient) AllocReportTurn(rep AllocTurnReport) error {
	req := struct {
		Token         string  `json:"token"`
		Op            string  `json:"op"`
		MemberID      string  `json:"member_id"`
		TradingDay    uint32  `json:"trading_day"`
		WTTime        uint32  `json:"wt_time"`
		BarLabel      uint64  `json:"bar_label"`
		Price         float64 `json:"price"`
		TargetShares  *int    `json:"target_shares"`
		MainBarsReady bool    `json:"main_bars_ready"`
	}{
		Token:         c.token,
		Op:            "alloc_report_turn",
		MemberID:      rep.MemberID,
		TradingDay:    rep.TradingDay,
		WTTime:        rep.WTTime,
		BarLabel:      rep.BarLabel,
		Price:         rep.Price,
		TargetShares:  rep.TargetShares,
		MainBarsReady: rep.MainBarsReady,
	}
	var resp ipcBaseResp
	if err := c.roundTripWithTimeout(req, &resp, ipcAllocTurnTimeout); err != nil {
		return err
	}
	if !resp.OK {
		return fmt.Errorf("ipc alloc_report_turn rejected: %s", resp.Error)
	}
	return nil
}

// AllocReportSkipped reports a skipped calculation turn (missing bar) to the allocation coordinator.
func (c *IPCClient) AllocReportSkipped(memberID string, tradingDay, wtTime uint32, barLabel uint64) error {
	req := struct {
		Token      string `json:"token"`
		Op         string `json:"op"`
		MemberID   string `json:"member_id"`
		TradingDay uint32 `json:"trading_day"`
		WTTime     uint32 `json:"wt_time"`
		BarLabel   uint64 `json:"bar_label"`
	}{
		Token:      c.token,
		Op:         "alloc_report_skipped",
		MemberID:   memberID,
		TradingDay: tradingDay,
		WTTime:     wtTime,
		BarLabel:   barLabel,
	}
	var resp ipcBaseResp
	if err := c.roundTrip(req, &resp); err != nil {
		return err
	}
	if !resp.OK {
		return fmt.Errorf("ipc alloc_report_skipped rejected: %s", resp.Error)
	}
	return nil
}
