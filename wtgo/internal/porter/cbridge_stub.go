//go:build !cgo || (!linux && !windows)

package porter

import (
	"fmt"
	"runtime"
)

func unsupportedErr() error {
	return fmt.Errorf("native WtPorter/WtBtPorter bridge requires linux/amd64 or windows/amd64 with CGO_ENABLED=1 (current: %s/%s)", runtime.GOOS, runtime.GOARCH)
}

func NewNativeBackend() (BacktestBackend, error)         { return nil, unsupportedErr() }
func NewNativeHFTBacktest() (HFTBacktestBackend, error)  { return nil, unsupportedErr() }
func NewNativeSELBacktest() (SELBacktestBackend, error)  { return nil, unsupportedErr() }
func NewNativeOnlineBackend() (OnlineBackend, error)     { return nil, unsupportedErr() }

func BridgeSizes() (barSize, tickSize, transSize, ordDtlSize, ordQueSize, ctxHandlerSize int) {
	return 0, 0, 0, 0, 0, 0
}
