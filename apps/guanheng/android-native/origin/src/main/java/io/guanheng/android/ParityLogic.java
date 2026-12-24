package io.guanheng.android;

import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

/** Pure-JVM domain validation and matching helpers shared with :app and tested by :origin:test. */
final class ParityLogic {
    static final Pattern SYMBOL_PATTERN = Pattern.compile("[0-9]{6}\\.(SH|SZ|BJ)");
    // Avoid Pattern.UNICODE_CHARACTER_CLASS: Android ART/ICU regex throws IllegalArgumentException in <clinit>.
    static final Pattern GROUP_NAME_PATTERN = Pattern.compile("[\\p{L}\\p{N}_ .+-]{1,48}");
    static final Pattern MEMBER_NAME_PATTERN = Pattern.compile("[a-zA-Z][a-zA-Z0-9_]{0,39}");
    static final Pattern WEEKDAYS_PATTERN = Pattern.compile("[01]{7}");
    static final Pattern HHMM_PATTERN = Pattern.compile("(?:[01][0-9]|2[0-3]):[0-5][0-9]");
    static final Pattern HEX_PATTERN = Pattern.compile("[0-9a-f]+");
    static final Set<String> RANGE_PERIODS = Set.of("m1", "m5", "d1");
    private static final List<String> CHART_PERIOD_ORDER = List.of("trace", "1m", "5m", "1d", "1w", "1mo");

    record AttributionRecord(String runId, String symbol, String brokerOrderId, String executionId) { }

    static final class AttributionIndex {
        private final Map<String, List<AttributionRecord>> byOrder;

        private AttributionIndex(Map<String, List<AttributionRecord>> byOrder) {
            this.byOrder = byOrder;
        }

        String match(String symbol, String brokerOrderId, String executionId, boolean isDeal) {
            if (symbol == null || symbol.isBlank() || brokerOrderId == null || brokerOrderId.isBlank()) {
                return null;
            }
            List<AttributionRecord> candidates = byOrder.get(orderKey(symbol, brokerOrderId));
            if (candidates == null || candidates.isEmpty()) {
                return null;
            }
            Set<String> runs = new HashSet<>();
            for (AttributionRecord record : candidates) {
                if (isDeal && record.executionId() != null && !record.executionId().isEmpty()
                        && !record.executionId().equals(executionId)) {
                    continue;
                }
                if (record.runId() != null && !record.runId().isBlank()) {
                    runs.add(record.runId());
                }
            }
            return runs.size() == 1 ? runs.iterator().next() : null;
        }

        int size() { return byOrder.size(); }
    }

    private ParityLogic() { }

    static List<String> moveSymbol(List<String> symbols, int fromIndex, int toIndex) {
        if (symbols == null || fromIndex < 0 || toIndex < 0
                || fromIndex >= symbols.size() || toIndex >= symbols.size() || fromIndex == toIndex) {
            return symbols == null ? List.of() : List.copyOf(symbols);
        }
        List<String> next = new ArrayList<>(symbols);
        String item = next.remove(fromIndex);
        next.add(toIndex, item);
        return Collections.unmodifiableList(next);
    }

    static List<String> supportedChartPeriods(List<String> minutePeriods, List<String> dailyPeriods) {
        Set<String> available = new LinkedHashSet<>();
        if (minutePeriods != null) {
            for (String p : minutePeriods) {
                if (p != null) {
                    String trimmed = p.trim();
                    available.add(trimmed);
                    if ("1m".equals(trimmed)) available.add("trace");
                }
            }
        }
        if (dailyPeriods != null) {
            for (String p : dailyPeriods) {
                if (p != null) available.add(p.trim());
            }
        }
        if (available.isEmpty()) {
            return List.of("trace", "1m", "5m", "1d", "1w");
        }
        List<String> ordered = new ArrayList<>();
        for (String candidate : CHART_PERIOD_ORDER) {
            if (available.contains(candidate)) ordered.add(candidate);
        }
        return ordered.isEmpty() ? List.of("trace", "1m", "1d") : Collections.unmodifiableList(ordered);
    }

    static AttributionIndex buildAttributionIndex(List<AttributionRecord> records) {
        Map<String, List<AttributionRecord>> map = new HashMap<>();
        if (records != null) {
            for (AttributionRecord record : records) {
                if (record == null || record.symbol() == null || record.symbol().isBlank()
                        || record.brokerOrderId() == null || record.brokerOrderId().isBlank()) {
                    continue;
                }
                map.computeIfAbsent(orderKey(record.symbol(), record.brokerOrderId()), ignored -> new ArrayList<>())
                        .add(record);
            }
        }
        return new AttributionIndex(map);
    }

    private static String orderKey(String symbol, String brokerOrderId) {
        return symbol.trim().toUpperCase(Locale.ROOT) + "\u0000" + brokerOrderId.trim();
    }

    static boolean isValidGroupName(String name) {
        return name != null && !name.trim().isEmpty() && GROUP_NAME_PATTERN.matcher(name).matches();
    }

    static boolean isValidMemberName(String name) {
        return name != null && MEMBER_NAME_PATTERN.matcher(name).matches();
    }

    static boolean isValidSchedule(String weekdays, String start, String stop) {
        if (weekdays == null || !WEEKDAYS_PATTERN.matcher(weekdays).matches() || !weekdays.contains("1")) {
            return false;
        }
        boolean hasStart = start != null && !start.isEmpty();
        boolean hasStop = stop != null && !stop.isEmpty();
        if (hasStart && !HHMM_PATTERN.matcher(start).matches()) return false;
        if (hasStop && !HHMM_PATTERN.matcher(stop).matches()) return false;
        if (hasStart && hasStop && start.compareTo(stop) >= 0) return false;
        return true;
    }

    static String operationStorageKey(String origin, String username, String groupId) {
        String safeOrigin = origin == null ? "" : origin.trim();
        String safeUser = username == null ? "" : username.trim();
        String safeGroup = groupId == null ? "" : groupId.trim();
        return "strategy-op:" + safeOrigin + ":" + safeUser + ":" + safeGroup;
    }

    static String validateArchiveTime(String hhmm) {
        if (hhmm == null || !HHMM_PATTERN.matcher(hhmm.trim()).matches()) {
            return "归档时间格式需为 HH:MM（15:30–23:59）";
        }
        String value = hhmm.trim();
        if (value.compareTo("15:30") < 0 || value.compareTo("23:59") > 0) {
            return "归档时间需在 15:30 至 23:59 之间";
        }
        return null;
    }

    static String validateRangeRequest(int startYmd, int endYmd, List<String> symbols,
                                       List<String> periods, boolean latestManifest) {
        if (startYmd < 19900101 || startYmd > 29991231 || endYmd < 19900101 || endYmd > 29991231) {
            return "请输入有效的起止日期";
        }
        if (startYmd > endYmd) {
            return "开始日期不能晚于结束日期";
        }
        if (periods == null || periods.isEmpty()) {
            return "请至少选择一个周期（m1 / m5 / d1）";
        }
        for (String p : periods) {
            if (p == null || !RANGE_PERIODS.contains(p)) {
                return "存在不支持的周期：" + p;
            }
        }
        boolean hasSymbols = false;
        if (symbols != null) {
            for (String s : symbols) {
                if (s == null || s.trim().isEmpty()) continue;
                hasSymbols = true;
                if (!SYMBOL_PATTERN.matcher(s.trim().toUpperCase(Locale.ROOT)).matches()) {
                    return "证券代码格式无效：" + s;
                }
            }
        }
        if (latestManifest && hasSymbols) {
            return "选择采集清单全部证券时请清空自选代码";
        }
        if (!latestManifest && !hasSymbols) {
            return "请填写证券代码或勾选最近采集清单全部证券";
        }
        return null;
    }

    static boolean filtersChanged(Set<String> origStrat, Set<String> newStrat,
                                  Set<String> origCode, Set<String> newCode,
                                  Set<String> origExec, Set<String> newExec) {
        return !safeSet(origStrat).equals(safeSet(newStrat))
                || !safeSet(origCode).equals(safeSet(newCode))
                || !safeSet(origExec).equals(safeSet(newExec));
    }

    private static Set<String> safeSet(Set<String> value) {
        return value == null ? Set.of() : value;
    }

    static boolean isValidHex(String value, int length) {
        return value != null && value.length() == length && HEX_PATTERN.matcher(value).matches();
    }

    static boolean isValidNewPassword(String password) {
        return password != null && password.length() >= 15 && password.length() <= 256;
    }

    static String validExecutionMode(String mode) {
        if ("read_only".equals(mode) || "local_paper".equals(mode) || "qmt_counter".equals(mode)) {
            return mode;
        }
        return "";
    }

    static boolean isSafeApiPath(String path) {
        if (path == null || (!path.startsWith("/v1/") && !path.startsWith("/admin/api/"))) {
            return false;
        }
        if (path.indexOf('\\') >= 0 || path.indexOf('#') >= 0) {
            return false;
        }
        int query = path.indexOf('?');
        String rawPath = query >= 0 ? path.substring(0, query) : path;
        for (String seg : rawPath.split("/", -1)) {
            String lower = seg.toLowerCase(Locale.ROOT);
            if (lower.equals("..") || lower.equals("%2e%2e") || lower.equals(".%2e") || lower.equals("%2e.")) {
                return false;
            }
        }
        return true;
    }

    static String safeFilename(String contentDisposition, String fallback) {
        if (contentDisposition == null || contentDisposition.isBlank()) return fallback;
        String candidate = null;
        for (String part : contentDisposition.split(";")) {
            String trimmed = part.trim();
            String lower = trimmed.toLowerCase(Locale.ROOT);
            if (lower.startsWith("filename=")) {
                candidate = trimmed.substring(9).trim();
                if (candidate.length() >= 2 && candidate.startsWith("\"") && candidate.endsWith("\"")) {
                    candidate = candidate.substring(1, candidate.length() - 1);
                }
                break;
            }
        }
        if (candidate == null || candidate.isBlank()) return fallback;
        int slash = Math.max(candidate.lastIndexOf('/'), candidate.lastIndexOf('\\'));
        if (slash >= 0) candidate = candidate.substring(slash + 1);
        candidate = candidate.replaceAll("[\\p{Cntrl}\"]", "").trim();
        if (candidate.isEmpty() || candidate.equals(".") || candidate.equals("..") || candidate.length() > 120) {
            return fallback;
        }
        return candidate;
    }
}
