# Third-Party Notices

This Go module (`wondertrader/wtgo`) uses the following external dependencies:

## `ta-lib.github.io/go`

- **Pinned Version**: `v0.8.4`
- **License**: **BSD 3-Clause License**
  - Upstream repository: https://github.com/TA-Lib/ta-lib
  - Upstream Go module: `ta-lib.github.io/go` (pure Go, zero external dependencies, zero CGO)
- **Compatibility with WonderTrader**: Fully compatible with WonderTrader's **MIT License** (permissive, no copyleft). Shares the exact same `0.8.4` core algorithms and stateful streaming semantics (`*Open` / `Update` / `Peek`) as Python's `TA-Lib 0.8.4`.
- **Integration Boundary**:
  - Imported strictly inside `wtgo/internal/talibind`.
  - The public strategy-facing package `wtgo/pkg/indicator` exposes only plain Go types and **zero** `ta-lib.github.io/go` types (verified by `TestZeroThirdPartyImportsInPublicIndicatorPkg`).
  - `wtgo/strategies/macdcross` imports only `pkg/cta` and `pkg/indicator`.
- **Memory & Safety**:
  - Uses TA-Lib's native O(1) stateful streaming API (`*Open` + `Update`), requiring only `lookback + 1` warmup bars and zero growing history slices (verified over 250,000 bars: ΔHeap ≈ 1.1 KB).
  - Non-finite `NaN` / `±Inf` bar inputs are rejected prior to `Update`, marking the bar `Ready = false` without poisoning stream state.

## `gopkg.in/yaml.v3`

- **Pinned Version**: `v3.0.1`
- **License**: **MIT / Apache-2.0**
- **Usage**: Parsing WonderTrader YAML runtime and trader configuration files.
