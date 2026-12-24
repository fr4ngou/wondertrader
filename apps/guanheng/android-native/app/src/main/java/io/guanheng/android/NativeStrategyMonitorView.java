package io.guanheng.android;

import android.app.AlertDialog;
import android.net.Uri;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

/** Strategy auxiliary views: runner logs, WT monitor panels, target history, trades, allocation & filters. */
final class NativeStrategyMonitorView {
    enum Mode { LOGS, MONITOR, TARGETS, TRADES, ALLOCATION, FILTERS }

    private final NativeActivity app;
    private final Mode mode;
    private final String groupId;
    private final String strategyId;
    private final String strategyVersion;

    // Monitor state
    private String scope = "portfolio";
    private String monitorPanel = "positions";
    private String member = "";
    // Target history pagination
    private String targetCursor;
    // Allocation state
    private String allocMember = "";
    private int allocTab;

    private NativeStrategyMonitorView(NativeActivity app, Mode mode, String groupId, String strategyId, String strategyVersion) {
        this.app = app;
        this.mode = mode;
        this.groupId = groupId == null ? "" : groupId;
        this.strategyId = strategyId == null ? "" : strategyId;
        this.strategyVersion = strategyVersion == null ? "" : strategyVersion;
    }

    static NativeStrategyMonitorView logs(NativeActivity app, String groupId) {
        return new NativeStrategyMonitorView(app, Mode.LOGS, groupId, "", "");
    }

    static NativeStrategyMonitorView monitor(NativeActivity app, String groupId) {
        return new NativeStrategyMonitorView(app, Mode.MONITOR, groupId, "", "");
    }

    static NativeStrategyMonitorView targetHistory(NativeActivity app, String strategyId, String version) {
        return new NativeStrategyMonitorView(app, Mode.TARGETS, "", strategyId, version);
    }

    static NativeStrategyMonitorView strategyTrades(NativeActivity app, String strategyId) {
        return new NativeStrategyMonitorView(app, Mode.TRADES, "", strategyId, "");
    }

    static NativeStrategyMonitorView allocation(NativeActivity app, String groupId, String strategyId) {
        return new NativeStrategyMonitorView(app, Mode.ALLOCATION, groupId, strategyId, "");
    }

    static NativeStrategyMonitorView filters(NativeActivity app, String groupId) {
        return new NativeStrategyMonitorView(app, Mode.FILTERS, groupId, "", "");
    }

    String title() {
        return switch (mode) {
            case LOGS -> "运行日志";
            case MONITOR -> "WT 运行监控";
            case TARGETS -> "目标记录";
            case TRADES -> "策略成交";
            case ALLOCATION -> "分账预览";
            case FILTERS -> "策略过滤器";
        };
    }

    void render(LinearLayout body) {
        switch (mode) {
            case LOGS -> renderLogs(body);
            case MONITOR -> renderMonitor(body);
            case TARGETS -> renderTargetHistory(body);
            case TRADES -> renderTrades(body);
            case ALLOCATION -> renderAllocation(body);
            case FILTERS -> renderFilters(body);
        }
    }

    private void renderLogs(LinearLayout body) {
        TextView state = app.hint("正在读取运行日志…");
        body.addView(state);
        String query = "/v1/ui/native-wt/monitor?scope=portfolio&panel=logs&group_id=" + Uri.encode(groupId) + "&member=";
        app.request(api -> api.get(query), data -> {
            List<JSONObject> lines = rows(data, "rows");
            if (lines.isEmpty()) {
                state.setText("暂无运行日志（状态：" + data.optString("state") + "）");
                return;
            }
            StringBuilder text = new StringBuilder();
            for (JSONObject line : lines) {
                text.append(line.optString("message")).append('\n');
            }
            state.setText("最近 " + lines.size() + " 行（已自动脱敏）");
            TextView logView = label(app, text.toString(), 11, INK, false);
            logView.setTypeface(android.graphics.Typeface.MONOSPACE);
            logView.setTextIsSelectable(true);
            LinearLayout box = panel(body);
            box.addView(logView);
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void renderMonitor(LinearLayout body) {
        String[] scopes = {"portfolio", "strategy", "channel"};
        String[] scopeLabels = {"组合", "策略", "通道"};
        int scopeIdx = "strategy".equals(scope) ? 1 : "channel".equals(scope) ? 2 : 0;
        tabs(body, scopeLabels, scopeIdx, idx -> {
            scope = scopes[idx];
            monitorPanel = "positions";
            member = "";
            app.open(NativeActivity.Tab.STRATEGY);
        });
        String[] panels = switch (scope) {
            case "strategy" -> new String[]{"positions", "signals", "trades", "rounds", "funds"};
            case "channel" -> new String[]{"positions", "orders", "trades", "funds"};
            default -> new String[]{"positions", "trades", "rounds", "funds", "performance"};
        };
        LinearLayout pRow = row(app);
        for (String p : panels) {
            TextView chip = badge(app, panelLabel(p), p.equals(monitorPanel) ? ACCENT : MUTED);
            action(chip, panelLabel(p), v -> { monitorPanel = p; app.open(NativeActivity.Tab.STRATEGY); });
            LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-2, -2);
            lp.rightMargin = dp(app, 6);
            pRow.addView(chip, lp);
        }
        pRow.setPadding(0, dp(app, 8), 0, dp(app, 8));
        body.addView(pRow);

        TextView state = app.hint("正在读取监控快照…");
        body.addView(state);
        String url = "/v1/ui/native-wt/monitor?scope=" + scope + "&panel=" + monitorPanel
                + "&group_id=" + Uri.encode(groupId) + "&member=" + Uri.encode(member);
        app.request(api -> api.get(url), data -> {
            String dataState = data.optString("state");
            List<String> members = new ArrayList<>();
            JSONArray srcMembers = data.optJSONArray("channel".equals(scope) ? "channels" : "strategies");
            if (srcMembers != null) for (int i = 0; i < srcMembers.length(); i++) members.add(srcMembers.optString(i));
            if (!"portfolio".equals(scope) && !members.isEmpty()) {
                if (member.isBlank()) member = members.get(0);
                entry(body, "成员选择", member, () -> {
                    String[] arr = members.toArray(new String[0]);
                    app.showDialog(new AlertDialog.Builder(app).setTitle("选择成员").setItems(arr, (d, i) -> {
                        member = arr[i];
                        app.open(NativeActivity.Tab.STRATEGY);
                    }));
                });
            }
            List<JSONObject> rows = rows(data, "rows");
            state.setText("状态：" + dataState + " · 共 " + data.optInt("total", rows.size()) + " 条"
                    + (data.optBoolean("local_channel") ? "（本地通道）" : ""));
            if (rows.isEmpty()) return;
            LinearLayout list = panel(body);
            int limit = Math.min(rows.size(), 60);
            for (int i = 0; i < limit; i++) {
                JSONObject item = rows.get(i);
                String title = firstNonBlank(item, "code", "symbol", "stdcode", "date", "time", "orderid");
                String summary = compactSummary(item);
                entry(list, title.isBlank() ? "#" + (i + 1) : title, summary,
                        () -> show(app, "记录详情", item.toString()));
            }
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void renderTargetHistory(LinearLayout body) {
        if (strategyId.isBlank() || strategyVersion.isBlank()) {
            body.addView(app.hint("缺少策略编号或版本，无法读取目标记录"));
            return;
        }
        TextView state = app.hint("正在读取目标记录…");
        body.addView(state);
        String url = "/v1/ui/strategy-target-history?strategy_id=" + Uri.encode(strategyId)
                + "&strategy_version=" + Uri.encode(strategyVersion) + "&limit=20"
                + (targetCursor == null ? "" : "&cursor=" + Uri.encode(targetCursor));
        app.request(api -> api.get(url), data -> {
            List<JSONObject> items = rows(data, "items");
            JSONObject source = at(data, "source");
            String reason = message(data, "reason", "");
            state.setText(reason.isBlank()
                    ? strategyId + " (" + strategyVersion + ") · " + items.size() + " 条变更"
                    : reason);
            if (source.optBoolean("incomplete_tail")) {
                warningBanner(body, "信号文件尾行尚未写完", "最后一行将在下次写入后完整展示。", AMBER);
            }
            if (!items.isEmpty()) {
                LinearLayout list = panel(body);
                for (JSONObject item : items) {
                    String kind = "initial".equals(item.optString("kind")) ? "首次" : "变更";
                    String sym = message(item, "symbol", "证券未知");
                    String qty = message(item, "target_quantity", "—");
                    String prev = item.isNull("previous_target_quantity") ? "" : item.optString("previous_target_quantity") + " → ";
                    String delta = item.isNull("change_quantity") ? "" : " (Δ" + item.optString("change_quantity") + ")";
                    String at = message(item, "changed_at", message(item, "occurred_at", "")).replace('T', ' ');
                    String refPrice = item.isNull("reference_price_cny") ? "—" : number(item.optDouble("reference_price_cny"), 3);
                    String weight = item.isNull("target_weight") ? "—" : number(item.optDouble("target_weight") * 100, 2) + "%";
                    String itemReason = message(item, "reason", "—");
                    entry(list, sym + " · " + kind, prev + qty + delta,
                            () -> show(app, sym + " 目标变更", "时间：" + at + "\n类型：" + kind
                                    + "\n目标数量：" + prev + qty + delta
                                    + "\n目标权重：" + weight
                                    + "\n参考价：" + refPrice
                                    + "\n说明：" + itemReason));
                }
            }
            String nextCursor = data.isNull("next_cursor") ? null : data.optString("next_cursor", null);
            Button prevBtn = button(app, "回到首页", false, v -> { targetCursor = null; app.open(NativeActivity.Tab.STRATEGY); });
            prevBtn.setEnabled(targetCursor != null);
            Button nextBtn = button(app, "下一页", true, v -> { targetCursor = nextCursor; app.open(NativeActivity.Tab.STRATEGY); });
            nextBtn.setEnabled(nextCursor != null && !nextCursor.isBlank());
            buttonRow(body, prevBtn, nextBtn);
        }, failure -> {
            if (failure instanceof NativeApi.ResponseError conflict && conflict.status == 409) {
                warningBanner(body, "信号快照已更新", "目标信号文件在翻页期间发生滚动，请重新读取首页。", AMBER);
                buttonRow(body, button(app, "重新读取首页", true, v -> { targetCursor = null; app.open(NativeActivity.Tab.STRATEGY); }));
            } else {
                state.setText(NativeActivity.error(failure));
            }
        });
    }

    private void renderTrades(LinearLayout body) {
        if (strategyId.isBlank()) { body.addView(app.hint("未选择策略")); return; }
        TextView state = app.hint("正在读取策略成交…");
        body.addView(state);
        app.request(api -> api.get("/v1/ui/native-wt/strategy-trades?strategy_id=" + Uri.encode(strategyId)), data -> {
            List<JSONObject> trades = rows(data, "trades");
            state.setText("策略组 " + data.optString("group_id") + " · 共 " + trades.size() + " 笔");
            if (trades.isEmpty()) return;
            LinearLayout list = panel(body);
            for (JSONObject t : trades) {
                String code = t.optString("code", "证券未知");
                String dir = t.optString("direction", "") + " " + t.optString("offset", "");
                String detail = dir.trim() + " · " + number(t.optDouble("price"), 3) + " × " + number(t.optDouble("volume"), 0);
                entry(list, code, detail, () -> show(app, "策略成交详情",
                        code + "\n时间：" + t.optString("time") + "\n方向：" + dir.trim()
                                + "\n价格：" + number(t.optDouble("price"), 3)
                                + "\n数量：" + number(t.optDouble("volume"), 0)
                                + "\n手续费：" + money(t.optDouble("fee"))));
            }
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void renderAllocation(LinearLayout body) {
        TextView state = app.hint("正在读取分账预览…");
        body.addView(state);
        StringBuilder path = new StringBuilder("/v1/ui/strategy-allocation");
        List<String> params = new ArrayList<>();
        if (!groupId.isBlank()) params.add("group_id=" + Uri.encode(groupId));
        if (!strategyId.isBlank()) params.add("strategy_id=" + Uri.encode(strategyId));
        if (!params.isEmpty()) path.append('?').append(String.join("&", params));
        String url = path.toString();
        app.request(api -> api.get(url), data -> {
            if (!data.optBoolean("available")) {
                state.setText(message(data, "reason", "当前策略暂未启用分账台账"));
                return;
            }
            List<JSONObject> members = rows(data, "members");
            if (members.isEmpty()) { state.setText("暂无分账成员记录"); return; }
            state.setText((data.optBoolean("live") ? "实盘分账" : "仿真分账")
                    + " · 交易日 " + message(data, "trading_day", "—"));
            JSONObject chosen = members.get(0);
            for (JSONObject m : members) if (allocMember.equals(m.optString("id"))) { chosen = m; break; }
            JSONObject active = chosen;
            if (members.size() > 1) {
                entry(body, "分账成员", active.optString("id"), () -> {
                    String[] ids = members.stream().map(m -> m.optString("id")).toArray(String[]::new);
                    app.showDialog(new AlertDialog.Builder(app).setTitle("选择成员").setItems(ids, (d, i) -> {
                        allocMember = ids[i];
                        app.open(NativeActivity.Tab.STRATEGY);
                    }));
                });
            }
            JSONObject sum = at(active, "summary");
            if (!sum.optBoolean("marks_complete", true)) {
                warningBanner(body, "估值不完整", "部分持仓缺少最新行情价，请谨慎参考净值。", AMBER);
            }
            LinearLayout kpi = panel(body);
            LinearLayout r1 = row(app);
            metric(r1, "策略权益", money(sum.optDouble("equity_cny")), INK, 18);
            metric(r1, "累计盈亏", signedMoney(sum.optDouble("pnl_cny")), movement(sum.optDouble("pnl_cny")), 18);
            kpi.addView(r1);
            LinearLayout r2 = row(app);
            metric(r2, "可用资金", money(sum.optDouble("available_cash_cny")), INK, 14);
            metric(r2, "持仓市值", money(sum.optDouble("market_value_cny")), INK, 14);
            metric(r2, "已实现", signedMoney(sum.optDouble("realized_cny")), movement(sum.optDouble("realized_cny")), 14);
            kpi.addView(r2);
            List<Double> curve = new ArrayList<>();
            List<String> dates = new ArrayList<>();
            for (JSONObject d : rows(active, "daily")) {
                double eq = d.optDouble("equity_cny");
                if (Double.isFinite(eq)) { curve.add(eq); dates.add(d.optString("date")); }
            }
            if (curve.size() >= 2) trend(kpi, "分账权益走势", curve, dates.get(0), dates.get(dates.size() - 1), ACCENT, 120);

            tabs(body, new String[]{"持仓", "委托", "成交"}, allocTab, idx -> {
                allocTab = idx;
                app.open(NativeActivity.Tab.STRATEGY);
            });
            LinearLayout list = panel(body);
            if (allocTab == 0) {
                List<JSONObject> pos = rows(active, "positions");
                if (pos.isEmpty()) list.addView(app.hint("无持仓"));
                for (JSONObject p : pos) {
                    String sym = p.optString("symbol");
                    String labelText = message(p, "name", sym);
                    entry(list, labelText + " " + sym, "股数 " + number(p.optDouble("quantity"), 0)
                                    + " · " + signedMoney(p.optDouble("float_profit_cny")),
                            sym.matches(SYMBOL) ? () -> app.openMarket(new Security(sym, labelText), NativeActivity.Tab.STRATEGY) : null);
                }
            } else if (allocTab == 1) {
                List<JSONObject> orders = rows(active, "orders");
                if (orders.isEmpty()) list.addView(app.hint("无委托"));
                for (JSONObject o : orders) {
                    entry(list, o.optString("symbol") + " · " + o.optString("side"),
                            o.optString("state") + " · " + o.optInt("filled") + "/" + o.optInt("quantity"), null);
                }
            } else {
                List<JSONObject> fills = rows(active, "fills");
                if (fills.isEmpty()) list.addView(app.hint("无成交"));
                for (JSONObject f : fills) {
                    String tag = f.optBoolean("shared") ? "合单分摊" : "独立";
                    entry(list, f.optString("symbol") + " · " + tag,
                            number(f.optDouble("price_cny"), 3) + " × " + f.optInt("quantity"),
                            () -> show(app, "分账成交详情", "成交编号：" + f.optString("event_id")
                                    + "\n类型：" + tag + "\n价格：" + number(f.optDouble("price_cny"), 3)
                                    + "\n数量：" + f.optInt("quantity") + "\n费用：" + money(f.optDouble("fee_cny"))));
                }
            }
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void renderFilters(LinearLayout body) {
        TextView state = app.hint("正在核对策略过滤器…");
        body.addView(state);
        String url = "/v1/ui/strategy-control/filters?group_id=" + Uri.encode(groupId);
        app.request(api -> api.get(url), data -> {
            String revision = data.optString("revision", "");
            boolean editable = data.optBoolean("editable");
            JSONObject options = at(data, "options");
            JSONObject selected = at(data, "selected");
            state.setText(editable ? "当前可编辑（策略组已停止且未布防定时/守护）"
                    : "当前只读：仅在策略组已停止、未布防定时/守护且无待核对操作时可编辑");

            Set<String> origStrat = toSet(selected.optJSONArray("strategy_filters"));
            Set<String> origCode = toSet(selected.optJSONArray("code_filters"));
            Set<String> origExec = toSet(selected.optJSONArray("executer_filters"));
            Set<String> curStrat = new LinkedHashSet<>(origStrat);
            Set<String> curCode = new LinkedHashSet<>(origCode);
            Set<String> curExec = new LinkedHashSet<>(origExec);

            Button saveBtn = button(app, "保存过滤器", true, null);
            saveBtn.setEnabled(false);
            CheckBox riskAck = new CheckBox(app);
            riskAck.setText("我确认修改过滤器并了解其对开平仓的影响");
            riskAck.setEnabled(editable);
            Runnable refreshSave = () -> saveBtn.setEnabled(editable && riskAck.isChecked()
                    && ParityLogic.filtersChanged(origStrat, curStrat, origCode, curCode, origExec, curExec));
            riskAck.setOnCheckedChangeListener((btn, checked) -> refreshSave.run());

            filterSection(body, "策略过滤器（strategy_filters）", options.optJSONArray("strategy_filters"), curStrat, editable, refreshSave);
            filterSection(body, "合约过滤器（code_filters）", options.optJSONArray("code_filters"), curCode, editable, refreshSave);
            filterSection(body, "执行器过滤器（executer_filters）", options.optJSONArray("executer_filters"), curExec, editable, refreshSave);

            body.addView(riskAck);
            saveBtn.setOnClickListener(v -> {
                try {
                    JSONObject bodyJson = new JSONObject();
                    bodyJson.put("revision", revision);
                    bodyJson.put("strategy_filters", new JSONArray(curStrat));
                    bodyJson.put("code_filters", new JSONArray(curCode));
                    bodyJson.put("executer_filters", new JSONArray(curExec));
                    saveBtn.setEnabled(false);
                    app.request(api -> api.write("PUT", url, bodyJson),
                            res -> {
                                Toast.makeText(app, "过滤器已保存", Toast.LENGTH_SHORT).show();
                                app.open(NativeActivity.Tab.STRATEGY);
                            },
                            err -> {
                                show(app, "保存失败", NativeActivity.error(err));
                                refreshSave.run();
                            });
                } catch (Exception err) {
                    show(app, "保存失败", NativeActivity.error(err));
                }
            });
            buttonRow(body, saveBtn);
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void filterSection(LinearLayout body, String title, JSONArray opts, Set<String> chosen,
                               boolean editable, Runnable onChange) {
        section(body, title);
        LinearLayout card = panel(body);
        if (opts == null || opts.length() == 0) {
            card.addView(app.hint("无可选项"));
            return;
        }
        for (int i = 0; i < opts.length(); i++) {
            String value = opts.optString(i);
            CheckBox cb = new CheckBox(app);
            cb.setText(value);
            cb.setChecked(chosen.contains(value));
            cb.setEnabled(editable);
            cb.setOnCheckedChangeListener((btn, checked) -> {
                if (checked) chosen.add(value);
                else chosen.remove(value);
                onChange.run();
            });
            card.addView(cb);
        }
    }

    private static Set<String> toSet(JSONArray arr) {
        Set<String> set = new LinkedHashSet<>();
        if (arr != null) for (int i = 0; i < arr.length(); i++) set.add(arr.optString(i));
        return set;
    }

    private static String panelLabel(String p) {
        return switch (p) {
            case "positions" -> "持仓";
            case "trades" -> "成交";
            case "orders" -> "委托";
            case "signals" -> "信号";
            case "rounds" -> "回合";
            case "funds" -> "资金";
            case "performance" -> "绩效";
            default -> p;
        };
    }

    private static String firstNonBlank(JSONObject obj, String... fields) {
        for (String f : fields) {
            String v = obj.optString(f, "");
            if (!v.isBlank()) return v;
        }
        return "";
    }

    private static String compactSummary(JSONObject obj) {
        List<String> parts = new ArrayList<>();
        for (String f : new String[]{"volume", "qty", "price", "dynprofit", "profit", "action", "state", "balance"}) {
            if (obj.has(f) && !obj.isNull(f)) parts.add(f + "=" + obj.optString(f));
            if (parts.size() >= 2) break;
        }
        return String.join(" ", parts);
    }
}
