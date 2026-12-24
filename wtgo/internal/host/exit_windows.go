//go:build windows

package host

import (
	"os"
	"syscall"
)

// ForceExit terminates the current process immediately on Windows without running
// C++ static destructors that may race inside WtPorter on shutdown.
func ForceExit(code int) {
	_ = os.Stdout.Sync()
	_ = os.Stderr.Sync()
	h, err := syscall.GetCurrentProcess()
	if err == nil {
		_ = syscall.TerminateProcess(h, uint32(code))
	}
	os.Exit(code)
}
