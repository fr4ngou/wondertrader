//go:build !cgo || (!linux && !windows)

package tools

import (
	"fmt"
	"runtime"

	"wondertrader/wtgo/pkg/cta"
)

func unsupported() error {
	return fmt.Errorf("native WT tools bridge requires linux/amd64 or windows/amd64 with CGO_ENABLED=1 (current: %s/%s)", runtime.GOOS, runtime.GOARCH)
}

func DtHelperReadDSBBars(runtimeDir, barFile string) ([]cta.Bar, error)    { return nil, unsupported() }
func DtHelperReadDSBTicks(runtimeDir, tickFile string) ([]cta.Tick, error) { return nil, unsupported() }
func DtHelperReadDMBBars(runtimeDir, barFile string) ([]cta.Bar, error)    { return nil, unsupported() }
func DtHelperReadDMBTicks(runtimeDir, tickFile string) ([]cta.Tick, error) { return nil, unsupported() }
func DtHelperReadDSBOrdQue(runtimeDir, f string) ([]cta.OrdQue, error)     { return nil, unsupported() }
func DtHelperReadDSBOrdDtl(runtimeDir, f string) ([]cta.OrdDtl, error)     { return nil, unsupported() }
func DtHelperReadDSBTrans(runtimeDir, f string) ([]cta.Trans, error)       { return nil, unsupported() }
func DtHelperStoreBars(runtimeDir, outFile string, bars []cta.Bar, period string) error {
	return unsupported()
}
func DtHelperStoreTicks(runtimeDir, outFile string, ticks []cta.Tick) error { return unsupported() }
func DtHelperStoreOrdQue(runtimeDir, outFile string, items []cta.OrdQue) error {
	return unsupported()
}
func DtHelperStoreOrdDtl(runtimeDir, outFile string, items []cta.OrdDtl) error {
	return unsupported()
}
func DtHelperStoreTrans(runtimeDir, outFile string, items []cta.Trans) error { return unsupported() }
func DtHelperDumpBars(runtimeDir, binFolder, csvFolder, filter string) error { return unsupported() }
func DtHelperDumpTicks(runtimeDir, binFolder, csvFolder, filter string) error {
	return unsupported()
}
func DtHelperTransCSVBars(runtimeDir, csvFolder, binFolder, period string) error {
	return unsupported()
}
func DtHelperResampleBars(runtimeDir, barFile string, fromTime, endTime uint64, period string, times uint32, sessInfo string) ([]cta.Bar, error) {
	return nil, unsupported()
}

func MsgQueRoundTrip(runtimeDir, url, topic, payload string) ([]MQMessage, error) {
	return nil, unsupported()
}

func DtServoVersion(runtimeDir string) (string, error) { return "", unsupported() }
func DtServoGetBarsByCount(runtimeDir, cfgFile, logCfg, stdCode, period string, count uint32, endTime uint64) ([]cta.Bar, error) {
	return nil, unsupported()
}
func DtServoGetBarsByRange(runtimeDir, cfgFile, logCfg, stdCode, period string, beginTime, endTime uint64) ([]cta.Bar, error) {
	return nil, unsupported()
}
func DtServoGetBarsByDate(runtimeDir, cfgFile, logCfg, stdCode, period string, uDate uint32) ([]cta.Bar, error) {
	return nil, unsupported()
}
func DtServoGetTicksByCount(runtimeDir, cfgFile, logCfg, stdCode string, count uint32, endTime uint64) ([]cta.Tick, error) {
	return nil, unsupported()
}
func DtServoGetTicksByRange(runtimeDir, cfgFile, logCfg, stdCode string, beginTime, endTime uint64) ([]cta.Tick, error) {
	return nil, unsupported()
}
func DtServoGetTicksByDate(runtimeDir, cfgFile, logCfg, stdCode string, uDate uint32) ([]cta.Tick, error) {
	return nil, unsupported()
}
func DtServoClearCache(runtimeDir string) error { return unsupported() }

func DtPorterVersion(runtimeDir string) (string, error) { return "", unsupported() }
func DtPorterRunSmoke(runtimeDir, cfgFile, logCfg, parserID, dumperID string, ticks []cta.Tick) (DtPorterResult, error) {
	return DtPorterResult{}, unsupported()
}

func ExecMonVersion(runtimeDir string) (string, error) { return "", unsupported() }
func ExecMonRun(runtimeDir, logCfg, cfgFile string, positions map[string]float64) (ExecMonResult, error) {
	return ExecMonResult{}, unsupported()
}

func TraderDumperRun(runtimeDir, logCfg, cfgFile string, waitMs int) (TraderDumpResult, error) {
	return TraderDumpResult{}, unsupported()
}
