package io.guanheng.android;

import android.app.AlertDialog;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeBacktestReport {
    private final NativeActivity app;
    private final JSONObject row;
    private final JSONObject summary;
    private final JSONObject performance;
    private final String runId;
    private final String receipt;

    NativeBacktestReport(NativeActivity app, JSONObject row) {
        this.app = app;
        this.row = row;
        summary = at(row, "summary");
        performance = at(summary, "performance");
        runId = row.optString("run_id");
        receipt = row.optString("receipt_sha256");
    }

    boolean ready() { return runId.matches("[a-f0-9]{32}") && receipt.matches("[a-f0-9]{64}"); }
    boolean isWtpy() { return row.optString("scope").equals("wtpy-native-backtest-v1"); }
    boolean matches(JSONObject data) { return runId.equals(data.optString("run_id")) && receipt.equals(data.optString("receipt_sha256")); }
    String route(String suffix) { return "/v1/ui/backtest/archive/" + runId + suffix + "?receipt_sha256=" + receipt; }
    static String title(JSONObject row) {
        return message(at(row, "configuration"), "label", message(at(at(row, "summary"), "strategy"), "id", "回测报告"));
    }
    static String window(JSONObject row) {
        JSONObject config = at(row, "configuration");
        String start = day(config.optString("start")), end = day(config.optString("end"));
        return start.isEmpty() || end.isEmpty() ? "区间未披露" : start + " 至 " + end;
    }
    static String day(String value) {
        if (!value.matches("[0-9]{8,14}")) return date(value);
        return value.substring(0, 4) + "-" + value.substring(4, 6) + "-" + value.substring(6, 8);
    }

    void preview(LinearLayout out) {
        double percent = performance.optDouble("total_return_pct");
        double pnl = summary.optDouble("net_pnl_cny");
        TextView caption = caption(app, Double.isFinite(percent) ? "累计收益" : "累计净盈亏（元）");
        out.addView(caption);
        out.addView(label(app, Double.isFinite(percent) ? percent(percent) : signedMoney(pnl), 34,
                movement(Double.isFinite(percent) ? percent : pnl), true));
        List<Double> points = new ArrayList<>();
        boolean gap = false;
        JSONArray preview = performance.optJSONArray("points");
        if (preview != null) for (int i = 0; i < preview.length(); i++) {
            JSONArray point = preview.optJSONArray(i);
            if (point != null && Double.isFinite(point.optDouble(1))) points.add(point.optDouble(1));
            else gap = true;
        }
        if (points.size() >= 2 && !gap) {
            JSONObject configuration = at(row, "configuration");
            trend(out, "回测收益曲线", points, day(configuration.optString("start")), day(configuration.optString("end")), ACCENT, 142);
        } else if (gap) out.addView(app.hint("报告收益数据存在缺口"));
        else if (ready() && isWtpy()) loadNativeCurve(out);
        else out.addView(app.hint("暂无足够的净值点绘制收益曲线"));
        section(out, "回测指标");
        LinearLayout first = row(app);
        double drawdown = performance.optDouble("observed_max_drawdown_pct");
        metric(first, "最大日末回撤", percent(-drawdown), movement(-drawdown), 18);
        metric(first, "初始资金", money(summary.optDouble("initial_capital_cny")), INK, 18);
        out.addView(first);
        LinearLayout second = row(app);
        metric(second, "成交笔数", number(summary.optDouble("trade_count"), 0), INK, 18);
        metric(second, "费用（元）", money(summary.optDouble("fees_cny")), INK, 18);
        out.addView(second);
        if (ready() && isWtpy()) {
            LinearLayout extraBox = column(app);
            out.addView(extraBox);
            loadPortfolioAndDatasets(extraBox);
        }
    }

    private void loadPortfolioAndDatasets(LinearLayout out) {
        app.request(api -> api.get(route("/wtpy") + "&limit=1"), data -> {
            if (!matches(data)) return;
            JSONObject portfolio = data.optJSONObject("portfolio");
            if (portfolio != null && portfolio.length() > 0) {
                renderPortfolio(out, portfolio);
            }
            JSONObject datasets = data.optJSONObject("datasets");
            if (datasets != null && datasets.length() > 0) {
                List<String> available = new ArrayList<>();
                for (String key : List.of("positions", "signals", "closes")) {
                    if (!datasets.isNull(key) && datasets.optInt(key, -1) >= 0) available.add(key);
                }
                if (!available.isEmpty()) {
                    section(out, "附加明细表");
                    LinearLayout card = panel(out);
                    for (String key : available) {
                        String label = switch (key) {
                            case "positions" -> "持仓明细";
                            case "signals" -> "信号明细";
                            case "closes" -> "平仓明细";
                            default -> key;
                        };
                        entry(card, label, datasets.optInt(key) + " 条", () -> openDataset(key, label));
                    }
                }
            }
        }, ignored -> { });
    }

    private void renderPortfolio(LinearLayout out, JSONObject portfolio) {
        section(out, "联合回测组合汇总");
        LinearLayout card = panel(out);
        double initialYuan = portfolio.optDouble("initial", 0) / 1000.0;
        double equityYuan = portfolio.optDouble("equity", 0) / 1000.0;
        double pnlYuan = portfolio.optDouble("pnl", 0) / 1000.0;
        double feesYuan = portfolio.optDouble("fees", 0) / 1000.0;
        double mddPct = portfolio.optDouble("max_drawdown", 0) * 100.0;
        LinearLayout r1 = row(app);
        metric(r1, "初始本金", money(initialYuan), INK, 16);
        metric(r1, "最终权益", money(equityYuan), INK, 16);
        card.addView(r1);
        LinearLayout r2 = row(app);
        metric(r2, "净盈亏", signedMoney(pnlYuan), movement(pnlYuan), 16);
        metric(r2, "手续费", money(feesYuan), INK, 16);
        card.addView(r2);
        entry(card, "最大回撤", percent(-mddPct), null);
        entry(card, "未成交 / 冲突股数",
                portfolio.optLong("unexecuted_qty") + " / " + portfolio.optLong("conflict_qty"), null);

        JSONObject recon = at(portfolio, "reconciliation");
        if (recon.length() > 0) {
            section(out, "组合对账核验");
            LinearLayout rCard = panel(out);
            entry(rCard, "组合成交合计", String.valueOf(recon.optLong("group_total_filled_qty")), null);
            entry(rCard, "成员分配合计", String.valueOf(recon.optLong("member_allocated_filled_qty")), null);
            entry(rCard, "权益差额", recon.optLong("residual") + " 厘", null);
        }

        JSONObject members = at(portfolio, "members");
        if (members.length() > 0) {
            section(out, "成员贡献明细");
            LinearLayout mCard = panel(out);
            for (String mName : keys(members)) {
                JSONObject m = at(members, mName);
                double mPnl = m.optDouble("pnl", 0) / 1000.0;
                double mFees = m.optDouble("fees", 0) / 1000.0;
                String retText = !m.isNull("return_pct") && Double.isFinite(m.optDouble("return_pct"))
                        ? " · " + percent(m.optDouble("return_pct")) : "";
                entry(mCard, mName, signedMoney(mPnl) + retText, () -> showMemberDetail(mName, m, mPnl, mFees));
            }
        }
    }

    private void showMemberDetail(String name, JSONObject m, double pnlYuan, double feesYuan) {
        StringBuilder sb = new StringBuilder();
        sb.append("净盈亏：").append(signedMoney(pnlYuan)).append(" 元\n");
        sb.append("手续费：").append(money(feesYuan)).append(" 元\n");
        if (!m.isNull("return_pct") && Double.isFinite(m.optDouble("return_pct"))) {
            sb.append("收益率：").append(percent(m.optDouble("return_pct"))).append('\n');
        }
        sb.append("未成交股数：").append(m.optLong("unexecuted_qty")).append('\n');
        sb.append("冲突股数：").append(m.optLong("conflict_qty")).append('\n');
        JSONArray sigs = m.optJSONArray("signals");
        JSONArray trds = m.optJSONArray("trades");
        JSONArray excs = m.optJSONArray("exceptions");
        sb.append("信号：").append(sigs == null ? 0 : sigs.length()).append(" 条\n");
        sb.append("成交：").append(trds == null ? 0 : trds.length()).append(" 笔\n");
        sb.append("异常：").append(excs == null ? 0 : excs.length()).append(" 条");
        if (excs != null && excs.length() > 0) {
            sb.append("\n\n最近异常：");
            for (int i = 0; i < Math.min(5, excs.length()); i++) {
                JSONObject e = excs.optJSONObject(i);
                if (e == null) continue;
                sb.append("\n• ").append(e.optLong("time")).append(' ')
                        .append(e.optString("code", "")).append(' ')
                        .append(e.optString("reason", ""));
            }
        }
        show(app, "成员贡献 · " + name, sb.toString());
    }

    private void openDataset(String key, String label) {
        app.request(api -> api.get(route("/wtpy/" + key) + "&offset=0&limit=50"), data -> {
            List<JSONObject> items = rows(data, "items");
            if (items.isEmpty()) { show(app, label, "暂无记录"); return; }
            StringBuilder sb = new StringBuilder();
            int count = Math.min(30, items.size());
            for (int i = 0; i < count; i++) {
                JSONObject item = items.get(i);
                if ("positions".equals(key)) {
                    sb.append(item.optString("date")).append(' ')
                            .append(item.optString("code")).append(" 持仓 ")
                            .append(item.optString("volume")).append(" 浮盈 ")
                            .append(item.optString("dynprofit")).append('\n');
                } else if ("signals".equals(key)) {
                    sb.append(item.optString("gentime")).append(' ')
                            .append(item.optString("code")).append(" 目标 ")
                            .append(item.optString("target")).append(" @ ")
                            .append(item.optString("sigprice")).append('\n');
                } else {
                    sb.append(item.optString("code")).append(' ')
                            .append(item.optString("direct")).append(" 盈亏 ")
                            .append(item.optString("profit")).append(" (")
                            .append(item.optString("opentime")).append("→")
                            .append(item.optString("closetime")).append(")\n");
                }
            }
            int total = data.optInt("total", items.size());
            if (total > count) sb.append("…共 ").append(total).append(" 条，完整表格可在 Web 端查看");
            show(app, label + "（前 " + count + " 条）", sb.toString().trim());
        }, err -> show(app, label, NativeActivity.error(err)));
    }

    private void loadNativeCurve(LinearLayout out) {
        LinearLayout chart = column(app);
        out.addView(chart);
        TextView state = app.hint("正在读取资金走势…");
        chart.addView(state);
        app.request(api -> api.get(route("/wtpy") + "&limit=1"), data -> {
            if (!matches(data)) { state.setText("返回的资金记录与所选报告不匹配"); return; }
            List<Double> values = new ArrayList<>();
            List<String> dates = new ArrayList<>();
            for (JSONObject fund : rows(data, "funds")) {
                double pnl = fund.optDouble("dynbalance");
                if (Double.isFinite(pnl)) { values.add(pnl); dates.add(day(fund.optString("date"))); }
            }
            if (values.size() < 2) { state.setText("暂无足够的资金记录绘制曲线"); return; }
            state.setText("动态盈亏（元）");
            trend(chart, "回测动态盈亏曲线", values, dates.get(0), dates.get(dates.size() - 1), ACCENT, 142);
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    void records(LinearLayout out, boolean trades, int offset) {
        if (!ready()) { out.addView(app.hint("该报告缺少可核验的运行编号或收据")); return; }
        boolean nativeReport = isWtpy();
        TextView status = app.hint("正在读取报告明细…");
        out.addView(status);
        String suffix = nativeReport ? "/wtpy" : trades ? "/ledger" : "/day-summaries";
        String path = route(suffix) + (trades ? "&offset=" + offset + "&limit=30" : "");
        app.request(api -> api.get(path), data -> {
            if (!matches(data)) {
                status.setText("返回的明细与所选报告不匹配");
                return;
            }
            JSONObject tradePage = nativeReport ? at(data, "trades") : data;
            if (!trades && !nativeReport) {
                daily(out, status, data.optJSONArray("points"));
                return;
            }
            List<JSONObject> rows = trades ? rows(tradePage, nativeReport ? "items" : "trades") : rows(data, "funds");
            if (!trades) {
                renderFunds(out, rows, offset);
                return;
            }
            if (trades && !nativeReport && !data.optBoolean("trades_available")) {
                status.setText("报告未提供可核验的成交记录");
                return;
            }
            status.setText(rows.isEmpty() ? "本报告没有可显示的" + (trades ? "成交记录" : "逐日数据") : "");
            if (rows.isEmpty()) return;
            status.setVisibility(android.view.View.GONE);
            LinearLayout page = column(app);
            out.addView(page);
            int shown = Math.min(30, rows.size());
            for (int i = 0; i < shown; i++) {
                JSONObject item = rows.get(i);
                entry(page, message(item, "symbol", "证券未知"), message(item, "price", "—") + "  ×  "
                        + message(item, "quantity", "—"), () -> show(app, "成交明细", item.optString("symbol")
                        + "\n时间  " + message(item, "time", "—") + "\n方向  " + side(item.optString("side"))
                        + "\n成交数量  " + message(item, "quantity", "—") + "\n费用  " + message(item, "fee_cny", "—")));
            }
            if (trades && offset + shown < tradePage.optInt("total", offset + shown)) {
                page.addView(button(app, "下一页成交", false, view -> {
                    out.removeAllViews();
                    records(out, true, offset + shown);
                }));
            }
            if (trades && offset > 0) page.addView(button(app, "上一页成交", false, view -> {
                out.removeAllViews();
                records(out, true, Math.max(0, offset - 30));
            }));
        }, failure -> status.setText(NativeActivity.error(failure)));
    }

    private void renderFunds(LinearLayout out, List<JSONObject> funds, int offset) {
        out.removeAllViews();
        if (funds.isEmpty()) { out.addView(app.hint("报告未发布逐日资金")); return; }
        int end = Math.min(funds.size(), offset + 30);
        out.addView(app.hint("第 " + (offset + 1) + "–" + end + " 个交易日，共 " + funds.size() + " 日"));
        LinearLayout controls = row(app);
        if (offset > 0) controls.addView(button(app, "上 30 日", false, view -> renderFunds(out, funds, offset - 30)),
                new LinearLayout.LayoutParams(0, -2, 1));
        if (end < funds.size()) controls.addView(button(app, "下 30 日", false, view -> renderFunds(out, funds, end)),
                new LinearLayout.LayoutParams(0, -2, 1));
        out.addView(controls);
        for (int i = offset; i < end; i++) {
            JSONObject fund = funds.get(i);
            entry(out, day(fund.optString("date")), "动态盈亏  " + money(fund.optDouble("dynbalance")), null);
        }
    }

    private void daily(LinearLayout out, TextView status, JSONArray points) {
        if (points == null || points.length() == 0) { status.setText("报告未发布逐日明细"); return; }
        status.setText("最近 " + Math.min(points.length(), 30) + " 个交易日");
        for (int i = points.length() - 1; i >= Math.max(0, points.length() - 30); i--) {
            JSONArray point = points.optJSONArray(i);
            if (point == null || !point.optString(0).matches("[0-9]{8}")) continue;
            JSONArray positions = point.optJSONArray(1);
            JSONArray buys = point.optJSONArray(2);
            JSONArray sells = point.optJSONArray(3);
            String date = day(point.optString(0));
            entry(out, date, positions == null ? "持仓未知" : "持仓 " + positions.length() + " 只", () -> show(app, date,
                    "持仓品种  " + count(positions) + "\n买入品种  " + count(buys) + "\n卖出品种  " + count(sells)));
        }
    }

    private static String count(JSONArray rows) { return rows == null ? "—" : String.valueOf(rows.length()); }

    void compare() {
        if (!ready()) return;
        app.request(api -> api.get("/v1/ui/backtest/archive-summaries"), result -> {
            List<JSONObject> other = rows(result, "runs");
            if (other.stream().noneMatch(this::matches)) { show(app, "报告对比", "原报告有变化，请重新从报告列表打开"); return; }
            other.removeIf(item -> item.optString("run_id").equals(runId) || !new NativeBacktestReport(app, item).ready());
            if (other.isEmpty()) { show(app, "对比报告", "当前只有一份可用报告"); return; }
            String[] names = other.stream().map(item -> title(item) + " · " + window(item)).toArray(String[]::new);
            app.showDialog(new AlertDialog.Builder(app).setTitle("选择对比报告").setItems(names, (dialog, index) -> {
                JSONObject right = other.get(index);
                if (isWtpy() || new NativeBacktestReport(app, right).isWtpy()) {
                    show(app, "报告对比", metrics(row) + "\n\n" + metrics(right)
                            + "\n\n以上为两份归档各自的结果，请核对区间和本金。");
                    return;
                }
                String path = "/v1/ui/backtest/comparison?left_run_id=" + runId + "&left_receipt_sha256=" + receipt
                        + "&right_run_id=" + right.optString("run_id") + "&right_receipt_sha256=" + right.optString("receipt_sha256");
                app.request(api -> api.get(path), comparison -> {
                    JSONObject leftMetrics = at(at(comparison, "left"), "metrics");
                    JSONObject rightMetrics = at(at(comparison, "right"), "metrics");
                    show(app, "报告对比", title(row) + "   " + percent(leftMetrics.optDouble("total_return_pct"))
                            + "\n" + title(right) + "   " + percent(rightMetrics.optDouble("total_return_pct"))
                            + "\n\n" + message(comparison, "reason", "以各报告实际记录的口径为准。"));
                }, failure -> show(app, "报告对比", NativeActivity.error(failure)));
            }).setNegativeButton("取消", null));
        }, failure -> show(app, "报告对比", NativeActivity.error(failure)));
    }

    private static String metrics(JSONObject item) {
        JSONObject summary = at(item, "summary");
        double rate = at(summary, "performance").optDouble("total_return_pct");
        return title(item) + "\n" + window(item) + "\n初始资金  " + money(summary.optDouble("initial_capital_cny")) + "\n"
                + (Double.isFinite(rate) ? "累计收益  " + percent(rate) : "累计净盈亏  " + signedMoney(summary.optDouble("net_pnl_cny")));
    }

    private static String side(String value) {
        return switch (value.toLowerCase(java.util.Locale.ROOT)) { case "buy" -> "买入"; case "sell" -> "卖出"; default -> "未公布"; };
    }
}
