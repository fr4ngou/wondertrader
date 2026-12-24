package host

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"

	"gopkg.in/yaml.v3"
)

// ValidateTraderModule enforces a strict TraderMocker-only whitelist for any
// configured trader module name or shared library filename.
func ValidateTraderModule(module string) error {
	m := strings.TrimSpace(module)
	if m == "" {
		return nil
	}
	if strings.ContainsAny(m, `/\`) || strings.Contains(m, "..") || filepath.Base(m) != m {
		return fmt.Errorf("trader module %q must be a bare module name without path separators or traversal", module)
	}
	low := strings.ToLower(m)
	for _, ext := range []string{".so", ".dll", ".dylib"} {
		low = strings.TrimSuffix(low, ext)
	}
	low = strings.TrimPrefix(low, "lib")
	if low != "tradermocker" {
		return fmt.Errorf("trader module %q is forbidden (only TraderMocker is allowed)", module)
	}
	return nil
}

// ValidateTraderConfigFile parses a JSON or YAML WonderTrader config file,
// recursively follows any "traders" references (inline arrays/objects or
// external JSON/YAML files relative to the config directory), and enforces
// that every trader entry's "module" is strictly "TraderMocker".
func ValidateTraderConfigFile(cfgPath string) error {
	visited := make(map[string]bool)
	return validateTraderConfigRecursive(cfgPath, visited)
}

func validateTraderConfigRecursive(cfgPath string, visited map[string]bool) error {
	absPath, err := filepath.Abs(cfgPath)
	if err != nil {
		return fmt.Errorf("resolve config path %s: %w", cfgPath, err)
	}
	if visited[absPath] {
		return nil
	}
	visited[absPath] = true

	raw, err := os.ReadFile(absPath)
	if err != nil {
		return fmt.Errorf("read config %s: %w", absPath, err)
	}
	var doc interface{}
	if jerr := json.Unmarshal(raw, &doc); jerr != nil {
		if yerr := yaml.Unmarshal(raw, &doc); yerr != nil {
			return fmt.Errorf("parse config %s (json: %v; yaml: %v)", absPath, jerr, yerr)
		}
	}
	if doc == nil {
		return fmt.Errorf("empty or unparseable config %s", absPath)
	}
	return inspectConfigNode(doc, filepath.Dir(absPath), absPath, false, visited)
}

func inspectConfigNode(node interface{}, baseDir, srcPath string, inTraders bool, visited map[string]bool) error {
	switch v := node.(type) {
	case map[string]interface{}:
		if inTraders {
			for k, modVal := range v {
				if strings.EqualFold(strings.TrimSpace(k), "module") {
					modStr, okStr := modVal.(string)
					if !okStr || strings.TrimSpace(modStr) == "" {
						return fmt.Errorf("invalid non-string or empty trader module in %s", srcPath)
					}
					if err := ValidateTraderModule(modStr); err != nil {
						return fmt.Errorf("%w (in %s)", err, srcPath)
					}
				}
			}
		}
		for k, child := range v {
			lk := strings.ToLower(strings.TrimSpace(k))
			if lk == "traders" {
				if err := inspectTradersValue(child, baseDir, srcPath, visited); err != nil {
					return err
				}
				continue
			}
			if inTraders && lk != "module" {
				if err := inspectConfigNode(child, baseDir, srcPath, false, visited); err != nil {
					return err
				}
			} else if !inTraders {
				if err := inspectConfigNode(child, baseDir, srcPath, false, visited); err != nil {
					return err
				}
			}
		}
	case map[interface{}]interface{}:
		m := make(map[string]interface{}, len(v))
		for k, val := range v {
			m[fmt.Sprintf("%v", k)] = val
		}
		return inspectConfigNode(m, baseDir, srcPath, inTraders, visited)
	case []interface{}:
		for _, elem := range v {
			if err := inspectConfigNode(elem, baseDir, srcPath, inTraders, visited); err != nil {
				return err
			}
		}
	}
	return nil
}

func inspectTradersValue(val interface{}, baseDir, srcPath string, visited map[string]bool) error {
	switch tv := val.(type) {
	case nil:
		return nil
	case string:
		ref := strings.TrimSpace(tv)
		if ref == "" {
			return nil
		}
		target := ref
		if !filepath.IsAbs(target) {
			target = filepath.Join(baseDir, ref)
		}
		return validateTraderConfigRecursive(target, visited)
	case []interface{}:
		for _, item := range tv {
			switch it := item.(type) {
			case string:
				if err := inspectTradersValue(it, baseDir, srcPath, visited); err != nil {
					return err
				}
			default:
				if err := inspectConfigNode(it, baseDir, srcPath, true, visited); err != nil {
					return err
				}
			}
		}
		return nil
	case map[string]interface{}, map[interface{}]interface{}:
		return inspectConfigNode(tv, baseDir, srcPath, true, visited)
	default:
		return fmt.Errorf("unsupported traders value type %T in %s", val, srcPath)
	}
}
