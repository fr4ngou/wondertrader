//go:build windows

package ghhost

import (
	"errors"
	"path/filepath"
	"sync"
	"syscall"
	"unsafe"
)

type cachedTraderProcs struct {
	dll     *syscall.DLL
	fnState *syscall.Proc
	fnStop  *syscall.Proc
}

var (
	traderProcsMu sync.Mutex
	traderProcs   = make(map[string]*cachedTraderProcs)
)

func loadTraderProcs(libPath string) (*cachedTraderProcs, error) {
	abs, err := filepath.Abs(libPath)
	if err != nil {
		return nil, err
	}
	if resolved, rerr := filepath.EvalSymlinks(abs); rerr == nil {
		abs = resolved
	}
	traderProcsMu.Lock()
	defer traderProcsMu.Unlock()
	if p, ok := traderProcs[abs]; ok {
		return p, nil
	}
	dll, err := syscall.LoadDLL(abs)
	if err != nil {
		return nil, err
	}
	fnState, err := dll.FindProc("qmtChannelState")
	if err != nil {
		_ = dll.Release()
		return nil, err
	}
	fnStop, err := dll.FindProc("qmtStopTrader")
	if err != nil {
		_ = dll.Release()
		return nil, err
	}
	entry := &cachedTraderProcs{dll: dll, fnState: fnState, fnStop: fnStop}
	traderProcs[abs] = entry
	return entry, nil
}

// QueryTraderChannelState calls TraderQmtProxy's qmtChannelState(run_id) inside this process.
func QueryTraderChannelState(libPath, runID string) (int, error) {
	if libPath == "" || runID == "" {
		return -1, errors.New("empty library path or run_id")
	}
	procs, err := loadTraderProcs(libPath)
	if err != nil {
		return -1, err
	}
	cID := append([]byte(runID), 0)
	r1, _, _ := procs.fnState.Call(uintptr(unsafe.Pointer(&cID[0])))
	return int(int32(r1)), nil
}

// DrainTraderChannel calls TraderQmtProxy's qmtStopTrader(run_id) inside this process.
func DrainTraderChannel(libPath, runID string) (bool, error) {
	if libPath == "" || runID == "" {
		return false, errors.New("empty library path or run_id")
	}
	procs, err := loadTraderProcs(libPath)
	if err != nil {
		return false, err
	}
	cID := append([]byte(runID), 0)
	r1, _, _ := procs.fnStop.Call(uintptr(unsafe.Pointer(&cID[0])))
	return int(int32(r1)) == 1, nil
}
