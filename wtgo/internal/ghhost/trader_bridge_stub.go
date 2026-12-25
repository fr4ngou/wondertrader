//go:build !cgo && !windows

package ghhost

import "errors"

// QueryTraderChannelState requires CGO on non-Windows platforms.
func QueryTraderChannelState(libPath, runID string) (int, error) {
	return -1, errors.New("cgo disabled")
}

// DrainTraderChannel requires CGO on non-Windows platforms.
func DrainTraderChannel(libPath, runID string) (bool, error) {
	return false, errors.New("cgo disabled")
}
