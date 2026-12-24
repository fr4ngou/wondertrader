package talibind

import (
	"fmt"
	"math"
	"reflect"
	"sort"
	"strings"

	talib "ta-lib.github.io/go"
	"ta-lib.github.io/go/abstract"
)

// Generic wraps any single-series streaming TA-Lib 0.8.4 function discovered via
// ta-lib.github.io/go/abstract + talib.Core.<FUNC>Open / Update.
type Generic struct {
	core        *talib.Core
	funcName    string
	inputFields []string
	outputNames []string
	optVals     []reflect.Value
	openMethod  reflect.Value
	minBars     int

	bufs      [][]float64
	updateFn  reflect.Value
	opened    bool
	values    map[string]float64
	nonFinite bool
}

func extractField(b BarInput, field string) float64 {
	switch field {
	case "open":
		return b.Open
	case "high":
		return b.High
	case "low":
		return b.Low
	case "close":
		return b.Close
	case "volume":
		return b.Volume
	case "hl2":
		return (b.High + b.Low) * 0.5
	case "hlc3":
		return (b.High + b.Low + b.Close) / 3.0
	case "ohlc4":
		return (b.Open + b.High + b.Low + b.Close) * 0.25
	default:
		return b.Close
	}
}

func isValidPriceField(field string) bool {
	switch field {
	case "open", "high", "low", "close", "volume", "hl2", "hlc3", "ohlc4":
		return true
	default:
		return false
	}
}

func normalizeOptName(name string) string {
	n := strings.ToLower(strings.TrimSpace(name))
	n = strings.TrimPrefix(n, "optin")
	n = strings.ReplaceAll(n, "_", "")
	return n
}

func toIntArg(v any) (int, error) {
	switch x := v.(type) {
	case int:
		if int64(x) <= math.MinInt32 || int64(x) > math.MaxInt32 {
			return 0, fmt.Errorf("integer %d out of supported int32 range", x)
		}
		return x, nil
	case int32:
		if x == math.MinInt32 {
			return 0, fmt.Errorf("integer %d is reserved TA-Lib sentinel", x)
		}
		return int(x), nil
	case int64:
		if x <= math.MinInt32 || x > math.MaxInt32 {
			return 0, fmt.Errorf("integer %d out of supported int32 range", x)
		}
		return int(x), nil
	case uint:
		if uint64(x) > math.MaxInt32 {
			return 0, fmt.Errorf("integer %d out of supported int32 range", x)
		}
		return int(x), nil
	case uint32:
		if x > math.MaxInt32 {
			return 0, fmt.Errorf("integer %d out of supported int32 range", x)
		}
		return int(x), nil
	case uint64:
		if x > math.MaxInt32 {
			return 0, fmt.Errorf("integer %d out of supported int32 range", x)
		}
		return int(x), nil
	case float64:
		if !isFinite(x) || x != math.Trunc(x) {
			return 0, fmt.Errorf("expected integer, got %v", x)
		}
		if x <= float64(math.MinInt32) || x > float64(math.MaxInt32) {
			return 0, fmt.Errorf("integer %v out of supported int32 range", x)
		}
		return int(x), nil
	default:
		return 0, fmt.Errorf("expected integer, got %T", v)
	}
}

func toFloatArg(v any) (float64, error) {
	switch x := v.(type) {
	case float64:
		if !isFinite(x) {
			return 0, fmt.Errorf("expected finite float, got %v", x)
		}
		return x, nil
	case float32:
		f := float64(x)
		if !isFinite(f) {
			return 0, fmt.Errorf("expected finite float, got %v", x)
		}
		return f, nil
	case int:
		return float64(x), nil
	case int32:
		return float64(x), nil
	case int64:
		return float64(x), nil
	default:
		return 0, fmt.Errorf("expected number, got %T", v)
	}
}

// NewGeneric constructs a bounded streaming indicator for any single-series TA-Lib 0.8.4 function.
// priceField may be "" (default "close" for single-real inputs) or one of open/high/low/close/volume/hl2/hlc3/ohlc4.
func NewGeneric(funcName string, priceField string, params map[string]any) (*Generic, error) {
	fnUpper := strings.ToUpper(strings.TrimSpace(funcName))
	if fnUpper == "" {
		return nil, fmt.Errorf("empty TA-Lib function name")
	}
	info, ok := abstract.Lookup(fnUpper)
	if !ok {
		return nil, fmt.Errorf("unsupported TA-Lib function %q", funcName)
	}

	core := talib.NewCore()
	coreVal := reflect.ValueOf(core)
	openMethod := coreVal.MethodByName(fnUpper + "Open")
	lookbackMethod := coreVal.MethodByName(fnUpper + "Lookback")
	if !openMethod.IsValid() || !lookbackMethod.IsValid() {
		return nil, fmt.Errorf("TA-Lib function %q has no streaming Open/Lookback API", fnUpper)
	}

	// Resolve input fields from abstract.FuncInfo.
	inputs := info.Inputs()
	optInputs := info.OptInputs()
	outputs := info.Outputs()

	var inputFields []string
	realCount := 0
	for _, in := range inputs {
		switch in.Kind {
		case abstract.InputPrice:
			if in.Flags&abstract.InPriceOpenInterest != 0 {
				return nil, fmt.Errorf("TA-Lib function %q requires open interest input which is unsupported", fnUpper)
			}
			if in.Flags&abstract.InPriceOpen != 0 {
				inputFields = append(inputFields, "open")
			}
			if in.Flags&abstract.InPriceHigh != 0 {
				inputFields = append(inputFields, "high")
			}
			if in.Flags&abstract.InPriceLow != 0 {
				inputFields = append(inputFields, "low")
			}
			if in.Flags&abstract.InPriceClose != 0 {
				inputFields = append(inputFields, "close")
			}
			if in.Flags&abstract.InPriceVolume != 0 {
				inputFields = append(inputFields, "volume")
			}
		case abstract.InputReal:
			realCount++
			if realCount > 1 {
				return nil, fmt.Errorf("TA-Lib function %q requires %d real inputs (only single-series functions are supported)", fnUpper, realCount)
			}
			inputFields = append(inputFields, "close")
		default:
			return nil, fmt.Errorf("TA-Lib function %q requires unsupported input kind %v", fnUpper, in.Kind)
		}
	}
	if len(inputFields) == 0 {
		return nil, fmt.Errorf("TA-Lib function %q has no inputs", fnUpper)
	}
	if priceField != "" {
		pf := strings.ToLower(strings.TrimSpace(priceField))
		if !isValidPriceField(pf) {
			return nil, fmt.Errorf("unsupported price field %q", priceField)
		}
		if len(inputFields) != 1 || inputs[0].Kind != abstract.InputReal {
			return nil, fmt.Errorf("price override %q is only valid for single-real TA-Lib functions (got %q)", priceField, fnUpper)
		}
		inputFields[0] = pf
	}

	// Match optional parameters to lookbackMethod signature.
	lbType := lookbackMethod.Type()
	if lbType.NumIn() != len(optInputs) {
		return nil, fmt.Errorf("TA-Lib function %q opt-input count mismatch (%d vs %d)", fnUpper, lbType.NumIn(), len(optInputs))
	}
	// Verify no unknown params were passed.
	knownNorm := make(map[string]int, len(optInputs))
	for i, opt := range optInputs {
		knownNorm[normalizeOptName(opt.ParamName)] = i
		knownNorm[strings.ToLower(opt.ParamName)] = i
	}
	normParams := make(map[int]any, len(params))
	seenKeys := make(map[int]string, len(params))
	paramKeys := make([]string, 0, len(params))
	for k := range params {
		paramKeys = append(paramKeys, k)
	}
	sort.Strings(paramKeys)
	for _, k := range paramKeys {
		v := params[k]
		idx, exists := knownNorm[strings.ToLower(k)]
		if !exists {
			idx, exists = knownNorm[normalizeOptName(k)]
		}
		if !exists {
			return nil, fmt.Errorf("unknown parameter %q for TA-Lib %s", k, fnUpper)
		}
		if prev, dup := seenKeys[idx]; dup {
			return nil, fmt.Errorf("duplicate aliased parameters %q and %q for TA-Lib %s", prev, k, fnUpper)
		}
		seenKeys[idx] = k
		normParams[idx] = v
	}

	optVals := make([]reflect.Value, len(optInputs))
	for i, opt := range optInputs {
		targetType := lbType.In(i)
		rawVal, provided := normParams[i]
		if !provided {
			switch targetType.Kind() {
			case reflect.Int, reflect.Int32, reflect.Int64:
				optVals[i] = reflect.ValueOf(int(opt.DefaultValue)).Convert(targetType)
			case reflect.Float64, reflect.Float32:
				optVals[i] = reflect.ValueOf(opt.DefaultValue).Convert(targetType)
			default:
				return nil, fmt.Errorf("unsupported opt parameter type %v for %s.%s", targetType, fnUpper, opt.ParamName)
			}
			continue
		}
		switch targetType.Kind() {
		case reflect.Int, reflect.Int32, reflect.Int64:
			iv, err := toIntArg(rawVal)
			if err != nil {
				return nil, fmt.Errorf("invalid param %s.%s: %w", fnUpper, opt.ParamName, err)
			}
			optVals[i] = reflect.ValueOf(iv).Convert(targetType)
		case reflect.Float64, reflect.Float32:
			fv, err := toFloatArg(rawVal)
			if err != nil {
				return nil, fmt.Errorf("invalid param %s.%s: %w", fnUpper, opt.ParamName, err)
			}
			optVals[i] = reflect.ValueOf(fv).Convert(targetType)
		default:
			return nil, fmt.Errorf("unsupported opt parameter type %v for %s.%s", targetType, fnUpper, opt.ParamName)
		}
	}

	// Validate parameters immediately via <FUNC>Lookback(...)
	lbOut := lookbackMethod.Call(optVals)
	if len(lbOut) != 2 {
		return nil, fmt.Errorf("unexpected lookback return count for %s", fnUpper)
	}
	if !lbOut[1].IsNil() {
		return nil, fmt.Errorf("invalid parameters for TA-Lib %s: %w", fnUpper, lbOut[1].Interface().(error))
	}
	lb := int(lbOut[0].Int())
	minBars := lb + 1
	if minBars < 1 {
		minBars = 1
	}

	// Verify openMethod accepts len(inputFields) slices + len(optVals) opts.
	openType := openMethod.Type()
	if openType.NumIn() != len(inputFields)+len(optVals) {
		return nil, fmt.Errorf("TA-Lib %sOpen input count mismatch (%d vs %d)", fnUpper, openType.NumIn(), len(inputFields)+len(optVals))
	}

	outNames := make([]string, len(outputs))
	for i, o := range outputs {
		n := strings.ToLower(strings.TrimPrefix(o.ParamName, "out"))
		if n == "" {
			n = fmt.Sprintf("out%d", i)
		}
		outNames[i] = n
	}

	bufs := make([][]float64, len(inputFields))
	for i := range bufs {
		bufs[i] = make([]float64, 0, minBars)
	}

	return &Generic{
		core:        core,
		funcName:    fnUpper,
		inputFields: inputFields,
		outputNames: outNames,
		optVals:     optVals,
		openMethod:  openMethod,
		minBars:     minBars,
		bufs:        bufs,
		values:      make(map[string]float64, len(outNames)),
	}, nil
}

func (g *Generic) OutputNames() []string {
	out := make([]string, len(g.outputNames))
	copy(out, g.outputNames)
	return out
}

func (g *Generic) IsSingleOutput() bool { return len(g.outputNames) == 1 }

func extractFloatResult(v reflect.Value) (float64, bool) {
	switch v.Kind() {
	case reflect.Float64, reflect.Float32:
		f := v.Float()
		return f, isFinite(f)
	case reflect.Int, reflect.Int32, reflect.Int64:
		return float64(v.Int()), true
	default:
		return math.NaN(), false
	}
}

func (g *Generic) PushBar(b BarInput) map[string]float64 {
	vals := make([]float64, len(g.inputFields))
	for i, fld := range g.inputFields {
		v := extractField(b, fld)
		if !isFinite(v) {
			g.nonFinite = true
			return nil
		}
		vals[i] = v
	}
	g.nonFinite = false

	if g.opened {
		args := make([]reflect.Value, len(vals))
		for i, v := range vals {
			args[i] = reflect.ValueOf(v)
		}
		res := g.updateFn.Call(args)
		if len(res) != len(g.outputNames)+1 || !res[len(res)-1].IsNil() {
			g.nonFinite = true
			return nil
		}
		for i, name := range g.outputNames {
			f, ok := extractFloatResult(res[i])
			if !ok {
				g.nonFinite = true
				return nil
			}
			g.values[name] = f
		}
		return g.copyValues()
	}

	for i, v := range vals {
		g.bufs[i] = append(g.bufs[i], v)
	}
	if len(g.bufs[0]) < g.minBars {
		return nil
	}

	args := make([]reflect.Value, 0, len(g.bufs)+len(g.optVals))
	for _, buf := range g.bufs {
		args = append(args, reflect.ValueOf(buf))
	}
	args = append(args, g.optVals...)

	res := g.openMethod.Call(args)
	if len(res) != len(g.outputNames)+2 || !res[len(res)-1].IsNil() {
		for i := range g.bufs {
			g.bufs[i] = dropOldest(g.bufs[i])
		}
		g.nonFinite = true
		return nil
	}
	streamVal := res[0]
	upd := streamVal.MethodByName("Update")
	if !upd.IsValid() {
		for i := range g.bufs {
			g.bufs[i] = dropOldest(g.bufs[i])
		}
		g.nonFinite = true
		return nil
	}
	// Always commit stream handle once Open() succeeds so warmup buffers are freed.
	g.updateFn = upd
	g.opened = true
	g.bufs = nil
	for i, name := range g.outputNames {
		f, ok := extractFloatResult(res[i+1])
		if !ok {
			g.nonFinite = true
			return nil
		}
		g.values[name] = f
	}
	return g.copyValues()
}

func (g *Generic) copyValues() map[string]float64 {
	out := make(map[string]float64, len(g.values))
	for k, v := range g.values {
		out[k] = v
	}
	return out
}

func (g *Generic) SingleValue() float64 {
	if !g.opened || g.nonFinite || len(g.outputNames) != 1 {
		return math.NaN()
	}
	return g.values[g.outputNames[0]]
}

func (g *Generic) Ready() bool {
	if !g.opened || g.nonFinite || len(g.values) != len(g.outputNames) {
		return false
	}
	for _, v := range g.values {
		if !isFinite(v) {
			return false
		}
	}
	return true
}
