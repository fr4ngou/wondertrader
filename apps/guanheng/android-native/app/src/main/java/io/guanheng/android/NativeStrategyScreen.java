package io.guanheng.android;

import android.app.AlertDialog;
import android.net.Uri;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeStrategyScreen {
    private final NativeActivity app;
    private int tab;
    private String search = "";
    private JSONObject selected;
    private JSONObject running;
    private String detail;

    NativeStrategyScreen(NativeActivity app) { this.app = app; }

    void header(LinearLayout root) {
        LinearLayout toolbar = toolbar(root, detail == null ? "策略" : detail, detail == null ? null : this::back);
        if (detail == null) icon(toolbar, NativeIcon.Kind.SEARCH, "搜索策略", INK, this::search);
        icon(toolbar, NativeIcon.Kind.REFRESH, "刷新策略", INK, this::renderAgain);
    }

    boolean back() {
        if (detail == null) return false;
        detail = null;
        renderAgain();
        return true;
    }

    void render(LinearLayout body) {
        if (detail != null) { details(body); return; }
        tabs(body, new String[]{"我的策略", "策略库", "运行记录"}, tab, index -> {
            tab = index;
            renderAgain();
        });
        LinearLayout content = column(app);
        body.addView(content);
        if (!search.isBlank() && tab != 2) entry(content, "筛选  " + search, "清除", () -> { search = ""; renderAgain(); });
        if (tab == 2) { runs(content); return; }
        TextView note = app.hint("正在读取策略目录…");
        content.addView(note);
        app.request(api -> api.get("/v1/ui/strategy-catalog"), result -> {
            content.removeView(note);
            List<JSONObject> active = rows(result, "running");
            List<JSONObject> strategies = rows(result, "strategies");
            String query = search.toLowerCase(Locale.ROOT);
            strategies.removeIf(item -> !name(item).toLowerCase(Locale.ROOT).contains(query)
                    && !item.optString("strategy_id").toLowerCase(Locale.ROOT).contains(query));
            strategies.sort(Comparator.comparing(item -> active.stream().noneMatch(run -> same(run, item))));
            if (strategies.isEmpty()) { content.addView(app.hint("没有符合条件的登记策略")); return; }
            if (tab == 0) {
                JSONObject featured = selected == null ? null : strategies.stream().filter(item -> same(item, selected)).findFirst().orElse(null);
                if (featured == null) featured = strategies.get(0);
                JSONObject picked = featured;
                featured(content, picked, active.stream().filter(item -> same(item, picked)).findFirst().orElse(null));
                if (strategies.size() > 1) section(content, "更多策略");
                for (JSONObject row : strategies) if (!same(row, picked)) {
                    JSONObject run = active.stream().filter(item -> same(item, row)).findFirst().orElse(null);
                    entry(content, name(row), status(run), () -> { selected = row; renderAgain(); });
                }
            } else {
                section(content, "已登记策略");
                for (JSONObject row : strategies) entry(content, name(row), version(row), () -> openDetail(row,
                        active.stream().filter(run -> same(run, row)).findFirst().orElse(null), "运行与持仓"));
            }
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void featured(LinearLayout body, JSONObject item, JSONObject run) {
        LinearLayout panel = panel(body);
        LinearLayout heading = row(app);
        heading.addView(label(app, name(item), 22, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
        heading.addView(label(app, status(run), 12, run == null ? MUTED : DOWN, true));
        panel.addView(heading);
        panel.addView(caption(app, version(item)));
        LinearLayout performance = column(app);
        panel.addView(performance);
        loadPerformance(performance, item, false);
        LinearLayout tools = row(app);
        tool(tools, item, run, "运行与持仓", NativeIcon.Kind.LAYERS);
        tool(tools, item, run, "目标仓位", NativeIcon.Kind.MARKET);
        panel.addView(tools);
        LinearLayout second = row(app);
        tool(second, item, run, "线上表现", NativeIcon.Kind.HISTORY);
        tool(second, item, run, "参数配置", NativeIcon.Kind.SETTINGS);
        panel.addView(second);
        panel.addView(button(app, "发起回测", true, view -> app.newBacktest(item.optString("strategy_id"), version(item))));
    }

    private void tool(LinearLayout parent, JSONObject item, JSONObject active, String title, NativeIcon.Kind kind) {
        LinearLayout slot = row(app);
        slot.addView(new NativeIcon(app, kind, ACCENT, 17), dp(app, 33), dp(app, 48));
        slot.addView(label(app, title, 13, INK, false));
        action(slot, title, view -> openDetail(item, active, title));
        parent.addView(slot, new LinearLayout.LayoutParams(0, dp(app, 48), 1));
    }

    private void openDetail(JSONObject item, JSONObject run, String title) {
        selected = item;
        running = run;
        detail = title;
        renderAgain();
    }

    private void details(LinearLayout body) {
        LinearLayout identity = panel(body);
        identity.addView(label(app, name(selected), 23, INK, true));
        identity.addView(app.hint(version(selected) + "  ·  " + status(running)));
        if (detail.equals("线上表现")) { loadPerformance(body, selected, true); return; }
        if (detail.equals("参数配置")) {
            body.addView(app.hint(message(selected, "description", "策略定义未发布参数说明")));
            choices(body);
            return;
        }
        TextView waiting = app.hint("正在核对 WT 状态…");
        identity.addView(waiting);
        String id = selected.optString("strategy_id");
        String page = detail;
        app.request(api -> api.get("/v1/ui/strategy-details?strategy_id=" + Uri.encode(id)), result -> {
            JSONObject calculation = at(result, "calculation");
            waiting.setText(message(result, "calculation_reason", calculation.length() == 0 ? "暂无此策略的 WT 运行结果" : ""));
            if (!id.equals(calculation.optString("strategy_id")) || !version(selected).equals(calculation.optString("strategy_version"))) return;
            JSONObject execution = at(result, "execution");
            if (execution.length() > 0) entry(body, "运行状态", message(execution, "state", status(running)), null);
            boolean targets = page.equals("目标仓位");
            List<JSONObject> lines = rows(calculation, "positions");
            for (JSONObject line : lines) {
                String symbol = message(line, "symbol", "证券未知");
                double weight = line.optDouble("target_weight");
                String value = targets ? "目标 " + (Double.isFinite(weight) ? number(weight * 100, 2) + "%" : "—")
                        : "实际数量 " + number(line.optDouble("broker_quantity"), 0);
                entry(body, symbol, value, null);
            }
            if (lines.isEmpty()) body.addView(app.hint(page.equals("目标仓位") ? "暂无已发布的目标仓位明细" : "暂无已发布的策略持仓明细"));
            body.addView(app.hint(at(result, "assignment").optString("reason")));
        }, failure -> waiting.setText(NativeActivity.error(failure)));
    }

    private void choices(LinearLayout body) {
        TextView state = app.hint("正在读取策略清单参数…");
        body.addView(state);
        app.request(api -> api.array("/v1/ui/backtest-jobs"), choices -> {
            for (int i = 0; i < choices.length(); i++) {
                JSONObject choice = choices.optJSONObject(i);
                if (choice == null || !selected.optString("strategy_id").equals(choice.optString("id"))
                        || !version(selected).equals(choice.optString("strategy_version"))) continue;
                JSONObject params = at(choice, "parameters");
                if (params.length() == 0) break;
                state.setText("历史回测默认参数");
                for (String key : keys(params)) {
                    JSONObject field = at(params, key);
                    entry(body, message(field, "label", key), message(field, "default", "—"), null);
                }
                return;
            }
            state.setText("当前版本未公开可显示的参数清单");
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void runs(LinearLayout body) {
        TextView status = app.hint("正在读取运行记录…");
        body.addView(status);
        app.request(api -> api.get("/v1/ui/strategy-control"), data -> {
            JSONObject current = at(data, "current_run");
            if (current.length() == 0) { status.setText("当前未发布策略组运行记录"); return; }
            status.setText("策略组  " + data.optString("group_id"));
            entry(body, "运行编号", message(current, "run_id", "—"), null);
            entry(body, "运行状态", message(current, "state", "—"), null);
            entry(body, "启动时间", message(current, "started_at", "—"), null);
        }, failure -> status.setText(NativeActivity.error(failure)));
    }

    private void loadPerformance(LinearLayout parent, JSONObject item, boolean expanded) {
        TextView state = app.hint("正在读取线上表现…");
        parent.addView(state);
        String id = item.optString("strategy_id"), version = item.optString("strategy_version", "");
        if (version.isBlank()) { state.setText("该策略尚未发布版本"); return; }
        app.request(api -> api.get("/v1/ui/live-strategy-performance?strategy_id=" + Uri.encode(id)
                + "&strategy_version=" + Uri.encode(version) + "&limit=90"), result -> {
            JSONObject requested = at(result, "requested");
            if (!id.equals(requested.optString("strategy_id")) || !version.equals(requested.optString("strategy_version"))) {
                state.setText("返回的策略版本与当前选择不一致");
                return;
            }
            JSONObject summary = at(result, "summary");
            double rate = summary.optDouble("return_pct");
            double nav = summary.optDouble("nav_cny");
            List<JSONObject> daily = rows(result, "daily");
            List<Double> curve = new ArrayList<>();
            List<String> dates = new ArrayList<>();
            for (JSONObject point : daily) {
                double value = point.optDouble("nav_cny");
                if (Double.isFinite(value)) { curve.add(value); dates.add(point.optString("date")); }
            }
            if (summary.length() == 0 && curve.isEmpty()) { state.setText(message(result, "reason", "暂无可用的线上表现")); return; }
            parent.removeView(state);
            LinearLayout stats = row(app);
            metric(stats, "累计收益", percent(rate), movement(rate), 24);
            metric(stats, "策略净值", money(nav), INK, 20);
            parent.addView(stats);
            if (curve.size() >= 2) trend(parent, "线上策略净值走势", curve, dates.get(0), dates.get(dates.size() - 1), UP, expanded ? 190 : 113);
            JSONObject latest = daily.isEmpty() ? new JSONObject() : daily.get(daily.size() - 1);
            LinearLayout facts = row(app);
            metric(facts, "初始资金", money(at(result, "baseline").optDouble("total_cny")), INK, 13);
            metric(facts, "持仓市值", money(latest.optDouble("market_value_cny")), INK, 13);
            String count = switch (latest.optString("positions_state")) {
                case "available", "empty" -> String.valueOf(rows(latest, "positions").size()); default -> "—";
            };
            metric(facts, "持仓数", count, INK, 13);
            parent.addView(facts);
            if (expanded || !"available".equals(result.optString("state"))) parent.addView(app.hint(message(result, "reason", "")));
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void search() {
        EditText query = new EditText(app);
        query.setSingleLine();
        query.setHint("策略名称或编号");
        query.setText(search);
        new AlertDialog.Builder(app).setTitle("搜索策略").setView(query).setNegativeButton("取消", null)
                .setPositiveButton("搜索", (dialog, which) -> {
                    search = query.getText().toString().strip();
                    tab = 1;
                    renderAgain();
                }).show();
    }

    private void renderAgain() { app.touchSession(); app.open(NativeActivity.Tab.STRATEGY); }
    private static boolean same(JSONObject left, JSONObject right) {
        return left.optString("strategy_id").equals(right.optString("strategy_id")) && version(left).equals(version(right));
    }
    private static String status(JSONObject run) { return run == null ? "已登记" : message(run, "status_label", "状态待核对"); }
    private static String name(JSONObject item) { return message(item, "display_name", item.optString("strategy_id")); }
    private static String version(JSONObject item) { return message(item, "strategy_version", "未发布版本"); }
}
