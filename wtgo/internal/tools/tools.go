package tools

// LibFileName returns the platform native shared library filename for a WT tool library base name.
func LibFileName(goos, base string) string {
	if goos == "windows" {
		return base + ".dll"
	}
	return "lib" + base + ".so"
}

// MQMessage represents a received WtMsgQue publication.
type MQMessage struct {
	ID    uint32 `json:"id"`
	Topic string `json:"topic"`
	Data  string `json:"data"`
}

// DtPorterResult summarizes an offline WtDtPorter ExtParser/ExtDumper run.
type DtPorterResult struct {
	Version      string   `json:"version"`
	ParserEvents int      `json:"parser_events"`
	ParserSubs   []string `json:"parser_subs,omitempty"`
	PushedTicks  int      `json:"pushed_ticks"`
	DumpedBars   int      `json:"dumped_bars"`
	DumpedTicks  int      `json:"dumped_ticks"`
}

// ExecMonResult summarizes a local WtExecMon simulation run.
type ExecMonResult struct {
	Version   string `json:"version"`
	Positions int    `json:"positions_set"`
	Committed bool   `json:"committed"`
}

// TraderDumpResult summarizes callbacks emitted by TraderDumper (local sim or configured channel).
type TraderDumpResult struct {
	Accounts  int `json:"accounts"`
	Orders    int `json:"orders"`
	Trades    int `json:"trades"`
	Positions int `json:"positions"`
}
