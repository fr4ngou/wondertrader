//go:build !windows

package host

import (
	"os"
	"syscall"
)

// ForceExit exits immediately without running C++ static destructors that may race
// inside WtPorter on shutdown (matching strategies/online_runtime.py os._exit policy).
func ForceExit(code int) {
	_ = os.Stdout.Sync()
	_ = os.Stderr.Sync()
	syscall.Exit(code)
}
