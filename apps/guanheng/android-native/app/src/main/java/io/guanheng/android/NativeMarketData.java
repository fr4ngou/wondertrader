package io.guanheng.android;

import android.net.Uri;
import android.os.SystemClock;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

final class NativeMarketData {
    static final String LIST = "/v1/ui/watchlists/default";
    static final String ACCOUNT = "/v1/ui/account/overview";
    static final String OBSERVATION = "/v1/ui/market-observation/";
    static final String SYMBOL = "[0-9]{6}\\.(SH|SZ|BJ)";
    static final List<Security> INDICES = List.of(new Security("000001.SH", "上证指数"),
            new Security("399001.SZ", "深证成指"), new Security("399006.SZ", "创业板指"));

    record Security(String code, String label) { }
    record Summary(Security security, Quote quote, List<Double> trace, long refreshedAt) {
        boolean needsRefresh() {
            return SystemClock.elapsedRealtime() - refreshedAt >= 30_000 || quote == null || quote.expired();
        }
    }
    record Quote(double last, double previous, double open, double high, double low, String when, long expiresAt) {
        double change() { return previous > 0 ? (last - previous) / previous * 100 : Double.NaN; }
        boolean valid() { return last > 0 && Double.isFinite(last); }
        boolean snapshot() { return expiresAt != Long.MAX_VALUE; }
        boolean expired() { return SystemClock.elapsedRealtime() >= expiresAt; }
        String source() { return snapshot() ? expired() ? "快照已过期" : "QMT 快照" : "日线收盘"; }
    }
    record Bar(String when, double open, double high, double low, double close, double volume) {
        boolean valid() {
            return Double.isFinite(open) && Double.isFinite(close) && Double.isFinite(high) && Double.isFinite(low)
                    && low > 0 && high >= Math.max(open, close) && low <= Math.min(open, close);
        }
    }
    record Series(List<Bar> bars, String reason, String kind) { }

    static List<Security> search(NativeApi api, String term) throws Exception {
        JSONObject data = api.get("/v1/ui/securities/search?query=" + Uri.encode(term) + "&limit=12");
        JSONArray rows = data.optJSONArray("results");
        List<Security> results = new ArrayList<>();
        if (rows == null) return results;
        for (int i = 0; i < rows.length(); i++) {
            JSONObject row = rows.optJSONObject(i);
            if (row == null) continue;
            String code = row.optString("symbol");
            if (code.matches(SYMBOL)) results.add(new Security(code, message(row, "name", code)));
        }
        return results;
    }

    static Security identify(NativeApi api, String symbol) throws Exception {
        for (Security index : INDICES) if (index.code().equals(symbol)) return index;
        try {
            for (Security match : search(api, symbol.substring(0, 6))) if (match.code().equals(symbol)) return match;
        } catch (NativeApi.ResponseError failure) {
            if (failure.status == 401) throw failure;
        }
        return new Security(symbol, symbol);
    }

    static Series series(NativeApi api, String symbol, String period, int limit) throws Exception {
        return series(api, symbol, period, limit, 0);
    }

    static Series series(NativeApi api, String symbol, String period, int limit, int tradingDays) throws Exception {
        String query = "/v1/ui/market/chart/" + Uri.encode(symbol) + "?limit=" + limit + "&period=" + period
                + (tradingDays > 0 ? "&trading_days=" + tradingDays : "");
        JSONObject data = api.get(query);
        JSONArray rows = data.optJSONArray("candles");
        List<Bar> bars = new ArrayList<>();
        if (data.optBoolean("data_available") && symbol.equals(data.optString("symbol"))
                && period.equals(data.optString("period")) && rows != null) {
            for (int i = 0; i < rows.length(); i++) {
                JSONObject row = rows.optJSONObject(i);
                if (row == null) continue;
                Bar bar = new Bar(row.optString("occurred_at"), row.optDouble("open"), row.optDouble("high"),
                        row.optDouble("low"), row.optDouble("close"), row.optDouble("volume"));
                if (bar.valid()) bars.add(bar);
            }
        }
        return new Series(List.copyOf(bars), message(data, "missing_reason", "所选周期暂无行情"), data.optString("source_kind"));
    }

    static List<String> supportedPeriods(JSONObject capabilities) {
        if (capabilities == null) return ParityLogic.supportedChartPeriods(null, null);
        JSONObject features = capabilities.optJSONObject("features");
        if (features == null) return ParityLogic.supportedChartPeriods(null, null);
        List<String> min = toStringList(features.optJSONObject("minute_chart"));
        List<String> day = toStringList(features.optJSONObject("daily_chart"));
        return ParityLogic.supportedChartPeriods(min, day);
    }

    private static List<String> toStringList(JSONObject feature) {
        if (feature == null || !feature.optBoolean("available", true)) return List.of();
        JSONArray arr = feature.optJSONArray("periods");
        if (arr == null) return List.of();
        List<String> list = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) list.add(arr.optString(i));
        return list;
    }

    static Quote quote(NativeApi api, String symbol) throws Exception {
        Series daily = series(api, symbol, "1d", 2);
        if (daily.kind().equals("qmt_proxy")) {
            try {
                long started = SystemClock.elapsedRealtime();
                JSONObject snapshot = api.get("/v1/ui/market/quote/" + Uri.encode(symbol));
                JSONObject row = snapshot.optJSONObject("quote");
                if (snapshot.optBoolean("data_available") && row != null && symbol.equals(row.optString("symbol"))) {
                    double age = row.optDouble("age_seconds");
                    double limit = row.optDouble("fresh_for_seconds", 15);
                    long remaining = !row.optBoolean("stale", true) && age >= 0 && Double.isFinite(limit) && limit > age
                            ? (long) (Math.min(limit - age, 60) * 1000) : 0;
                    Quote quote = new Quote(row.optDouble("last_price"), row.optDouble("previous_close"), row.optDouble("open"),
                            row.optDouble("high"), row.optDouble("low"), row.optString("captured_at"), started + remaining);
                    if (quote.valid()) return quote;
                }
            } catch (NativeApi.ResponseError failure) {
                if (failure.status == 401) throw failure;
            }
        }
        List<Bar> bars = daily.bars();
        if (bars.isEmpty()) return null;
        Bar last = bars.get(bars.size() - 1);
        double previous = bars.size() > 1 ? bars.get(bars.size() - 2).close() : Double.NaN;
        return new Quote(last.close(), previous, last.open(), last.high(), last.low(), last.when(), Long.MAX_VALUE);
    }

    static List<Double> intraday(Series series) {
        List<Bar> bars = series.bars();
        if (bars.isEmpty()) return List.of();
        String session = date(bars.get(bars.size() - 1).when());
        List<Double> points = new ArrayList<>();
        for (Bar bar : bars) if (session.equals(date(bar.when()))) points.add(bar.close());
        return points;
    }

    static String date(String value) { return value.substring(0, Math.min(value.length(), 10)); }

    static String message(JSONObject row, String key, String fallback) {
        return row.isNull(key) ? fallback : row.optString(key, fallback);
    }

    static String number(double value, int decimals) {
        return Double.isFinite(value) ? String.format(Locale.ROOT, "%." + decimals + "f", value) : "—";
    }

    static String signed(double value, int decimals) {
        return Double.isFinite(value) ? String.format(Locale.ROOT, "%+." + decimals + "f", value) : "—";
    }

    static String percent(double value) { return Double.isFinite(value) ? signed(value, 2) + "%" : "—"; }
}
