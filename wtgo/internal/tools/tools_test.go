package tools

import "testing"

func TestLibFileName(t *testing.T) {
	cases := []struct {
		base string
		lin  string
		win  string
	}{
		{"WtDtHelper", "libWtDtHelper.so", "WtDtHelper.dll"},
		{"WtMsgQue", "libWtMsgQue.so", "WtMsgQue.dll"},
		{"WtDtServo", "libWtDtServo.so", "WtDtServo.dll"},
		{"WtDtPorter", "libWtDtPorter.so", "WtDtPorter.dll"},
		{"WtExecMon", "libWtExecMon.so", "WtExecMon.dll"},
		{"TraderDumper", "libTraderDumper.so", "TraderDumper.dll"},
	}
	for _, tc := range cases {
		if got := LibFileName("linux", tc.base); got != tc.lin {
			t.Fatalf("LibFileName(linux, %q) = %q, want %q", tc.base, got, tc.lin)
		}
		if got := LibFileName("windows", tc.base); got != tc.win {
			t.Fatalf("LibFileName(windows, %q) = %q, want %q", tc.base, got, tc.win)
		}
	}
}
