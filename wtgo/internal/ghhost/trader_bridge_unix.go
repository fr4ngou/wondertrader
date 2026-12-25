//go:build cgo && !windows

package ghhost

/*
#cgo LDFLAGS: -ldl
#include <dlfcn.h>
#include <stdlib.h>

typedef int (*qmt_fn_t)(const char*);

static void* gh_open_lib(const char* path) {
    return dlopen(path, RTLD_NOW | RTLD_LOCAL);
}

static void gh_close_lib(void* h) {
    if (h) dlclose(h);
}

static void* gh_sym(void* h, const char* name) {
    return dlsym(h, name);
}

static int gh_call_qmt(void* fn, const char* run_id) {
    if (!fn) return -1;
    return ((qmt_fn_t)fn)(run_id);
}
*/
import "C"

import (
	"errors"
	"fmt"
	"path/filepath"
	"sync"
	"unsafe"
)

type cachedTraderSyms struct {
	handle    unsafe.Pointer
	fnState   unsafe.Pointer
	fnStop    unsafe.Pointer
}

var (
	traderSymsMu sync.Mutex
	traderSyms   = make(map[string]*cachedTraderSyms)
)

func loadTraderSyms(libPath string) (*cachedTraderSyms, error) {
	abs, err := filepath.Abs(libPath)
	if err != nil {
		return nil, err
	}
	if resolved, rerr := filepath.EvalSymlinks(abs); rerr == nil {
		abs = resolved
	}
	traderSymsMu.Lock()
	defer traderSymsMu.Unlock()
	if s, ok := traderSyms[abs]; ok {
		return s, nil
	}
	cPath := C.CString(abs)
	defer C.free(unsafe.Pointer(cPath))
	h := C.gh_open_lib(cPath)
	if h == nil {
		return nil, fmt.Errorf("dlopen %s failed: %s", abs, C.GoString(C.dlerror()))
	}
	cState := C.CString("qmtChannelState")
	defer C.free(unsafe.Pointer(cState))
	cStop := C.CString("qmtStopTrader")
	defer C.free(unsafe.Pointer(cStop))
	fnState := C.gh_sym(h, cState)
	fnStop := C.gh_sym(h, cStop)
	if fnState == nil || fnStop == nil {
		C.gh_close_lib(h)
		return nil, fmt.Errorf("library %s missing qmtChannelState/qmtStopTrader symbols", abs)
	}
	entry := &cachedTraderSyms{handle: h, fnState: fnState, fnStop: fnStop}
	traderSyms[abs] = entry
	return entry, nil
}

// QueryTraderChannelState calls TraderQmtProxy's qmtChannelState(run_id) inside this process.
func QueryTraderChannelState(libPath, runID string) (int, error) {
	if libPath == "" || runID == "" {
		return -1, errors.New("empty library path or run_id")
	}
	syms, err := loadTraderSyms(libPath)
	if err != nil {
		return -1, err
	}
	cID := C.CString(runID)
	defer C.free(unsafe.Pointer(cID))
	return int(C.gh_call_qmt(syms.fnState, cID)), nil
}

// DrainTraderChannel calls TraderQmtProxy's qmtStopTrader(run_id) inside this process.
func DrainTraderChannel(libPath, runID string) (bool, error) {
	if libPath == "" || runID == "" {
		return false, errors.New("empty library path or run_id")
	}
	syms, err := loadTraderSyms(libPath)
	if err != nil {
		return false, err
	}
	cID := C.CString(runID)
	defer C.free(unsafe.Pointer(cID))
	return int(C.gh_call_qmt(syms.fnStop, cID)) == 1, nil
}
