package io.guanheng.android;

import android.annotation.SuppressLint;
import android.app.AlertDialog;
import android.app.DatePickerDialog;
import android.content.Context;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.time.LocalDate;
import java.time.ZoneId;
import java.time.format.DateTimeParseException;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeBacktestScreen {
    private static final String JOBS = "/v1/ui/backtest-jobs";
    private static final String GROUPS = "/v1/ui/strategy-control/groups";
    private static final String ARCHIVE = "/v1/ui/backtest/archive-summaries";
    private static final String SHELF = "/v1/ui/backtest-shelf";
    private final NativeActivity app;
    private final Map<String, JSONObject> activeShelfByRun = new LinkedHashMap<>();
    private JSONObject strategy;
    private String selectedGroupId = "";
    private JSONObject selectedGroupDef;
    private JSONObject report;
    private LocalDate end;
    private LocalDate start;
    private String task;
    private String preferredId = "";
    private String preferredVersion = "";
    private boolean creating;
    private int listPage;
    private int reportPage;
    private String sending;
    private String submitError = "";
    private int slip;
    private String units = "ticks";
    private String instruments = "";
    private String benchmark = "";
    private String jointCapital = "";
    private String jointCommBps = "0";
    private String jointMinFee = "0";
    private String jointSellTaxBps = "0";
    private boolean jointAllocate;
    private final Map<String, String> jointWeights = new LinkedHashMap<>();
    private final Map<String, Map<String, Object>> memberEdited = new LinkedHashMap<>();
    private JSONObject replayConfig;
    private JSONObject replayOptions;
    private boolean replayApplied;
    private final Map<String, Object> edited = new LinkedHashMap<>();

    private record Pending(String id, JSONObject body) { }

    NativeBacktestScreen(NativeActivity app) {
        this.app = app;
        resetDates();
        Pending pending = pending();
        if (pending != null) task = pending.id();
    }

    private String storageKey() { return "backtest:" + app.origin() + ":" + app.username(); }
    private String pendingKey() { return storageKey() + ":pending"; }

    private Pending pending() {
        String saved = app.getPreferences(Context.MODE_PRIVATE).getString(pendingKey(), "");
        try {
            JSONObject data = new JSONObject(saved);
            String id = data.getString("id");
            if (UUID.fromString(id).toString().equals(id)) return new Pending(id, data.getJSONObject("body"));
        } catch (JSONException | IllegalArgumentException invalid) { }
        return null;
    }

    void newFor(String id, String version) {
        Pending pending = pending();
        if (pending != null) {
            creating = false;
            report = null;
            task = pending.id();
            return;
        }
        creating = true;
        report = null;
        task = null;
        strategy = null;
        selectedGroupId = "";
        selectedGroupDef = null;
        replayConfig = null;
        replayOptions = null;
        replayApplied = false;
        edited.clear();
        memberEdited.clear();
        jointCapital = "";
        jointCommBps = "0";
        jointMinFee = "0";
        jointSellTaxBps = "0";
        jointAllocate = false;
        jointWeights.clear();
        preferredId = id;
        preferredVersion = version;
        submitError = "";
        resetDates();
    }

    void header(LinearLayout root) {
        String title = report != null ? "回测报告" : task != null ? "回测任务" : creating ? "新建回测" : "回测";
        boolean inner = report != null || task != null || creating;
        LinearLayout bar = toolbar(root, title, inner ? this::back : null);
        if (creating) topAction(bar, "重置", () -> {
            replayConfig = null;
            replayOptions = null;
            replayApplied = false;
            if (strategy != null) applyChoice(strategy);
            else resetDates();
            reopen();
        });
        else if (!inner) topAction(bar, "＋ 新建", () -> app.newBacktest("", ""));
    }

    boolean back() {
        if (!creating && report == null && task == null) return false;
        creating = false;
        report = null;
        task = null;
        reopen();
        return true;
    }

    void render(LinearLayout body) {
        if (report != null) showReport(body);
        else if (task != null) task(body);
        else if (creating) create(body);
        else list(body);
    }

    private void list(LinearLayout body) {
        tabs(body, new String[]{"记录", "运行中", "已归档"}, listPage, index -> {
            listPage = index;
            reopen();
        });
        String last = app.getPreferences(Context.MODE_PRIVATE).getString(storageKey(), null);
        if (listPage == 1) { jobs(body, last); return; }
        if (listPage == 2) { shelvedList(body); return; }
        if (last != null) entry(body, "上次提交", "核对任务", () -> showTask(last));
        section(body, "正式报告");
        TextView state = app.hint("正在读取报告目录…");
        body.addView(state);
        app.request(api -> {
            JSONObject index = api.get(ARCHIVE);
            JSONObject shelf = null;
            try { shelf = api.get(SHELF); }
            catch (NativeApi.ResponseError err) { if (err.status == 401) throw err; }
            return new Object[]{index, shelf};
        }, bundle -> {
            JSONObject index = (JSONObject) bundle[0];
            JSONObject shelf = (JSONObject) bundle[1];
            activeShelfByRun.clear();
            if (shelf != null) {
                for (JSONObject item : rows(shelf, "items")) {
                    if (!item.optBoolean("archived")) {
                        String rid = item.optString("run_id", "");
                        if (!rid.isBlank()) activeShelfByRun.put(rid, item);
                    }
                }
            }
            List<JSONObject> reports = rows(index, "runs");
            state.setText(reports.isEmpty() ? "还没有正式回测报告" : reports.size() + " 份正式报告");
            for (JSONObject row : reports) {
                JSONObject summary = at(row, "summary");
                JSONObject performance = at(summary, "performance");
                double rate = performance.optDouble("total_return_pct");
                double pnl = summary.optDouble("net_pnl_cny");
                String runId = row.optString("run_id", "");
                LinearLayout card = panel(body);
                LinearLayout heading = row(app);
                heading.addView(label(app, NativeBacktestReport.title(row), 16, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
                heading.addView(label(app, Double.isFinite(rate) ? percent(rate) : signedMoney(pnl), 18,
                        movement(Double.isFinite(rate) ? rate : pnl), true));
                card.addView(heading);
                card.addView(caption(app, NativeBacktestReport.window(row)));
                String version = message(at(summary, "strategy"), "version", "版本未记录");
                String shortRun = runId.length() >= 8 ? " · #" + runId.substring(0, 8) : "";
                card.addView(caption(app, version + shortRun
                        + (activeShelfByRun.containsKey(runId) ? " · 可归档" : "")));
                action(card, "打开报告 " + NativeBacktestReport.title(row), view -> openReport(row));
            }
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void shelvedList(LinearLayout body) {
        section(body, "已归档管理记录");
        TextView state = app.hint("正在读取已归档报告…");
        body.addView(state);
        app.request(api -> api.get(SHELF), data -> {
            List<JSONObject> items = rows(data, "items");
            items.removeIf(item -> !item.optBoolean("archived"));
            int skipped = data.optInt("skipped", 0);
            state.setText(items.isEmpty()
                    ? "暂无已归档报告" + (skipped > 0 ? "（跳过 " + skipped + " 条非受管记录）" : "")
                    : "已归档 " + items.size() + " 份" + (skipped > 0 ? " · 跳过 " + skipped + " 条" : ""));
            for (JSONObject item : items) {
                String key = item.optString("key", "");
                String runId = item.optString("run_id", "");
                String receipt = item.optString("receipt_sha256", "");
                String revision = item.optString("revision", "");
                LinearLayout card = panel(body);
                card.addView(label(app, message(item, "strategy", "回测报告"), 16, INK, true));
                if (!runId.isBlank()) card.addView(caption(app, "报告编号：" + runId));
                if (!item.isNull("started_at")) card.addView(caption(app, "运行时间：" + item.optString("started_at").replace('T', ' ')));
                if (!item.isNull("archived_at")) card.addView(caption(app, "归档时间：" + item.optString("archived_at").replace('T', ' ')));
                boolean canRestore = ParityLogic.isValidHex(key, 32) && ParityLogic.isValidHex(runId, 32)
                        && ParityLogic.isValidHex(receipt, 64) && ParityLogic.isValidHex(revision, 32);
                Button restoreBtn = button(app, "恢复到正式列表", true, v -> app.showDialog(new AlertDialog.Builder(app)
                        .setTitle("恢复报告到正式列表？")
                        .setMessage("报告编号：" + runId + "\n恢复后可在「记录」及 Web 正式列表中查看。")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("确认恢复", (d, w) -> shelfMove(key, "restore", runId, receipt, revision, v))));
                restoreBtn.setEnabled(canRestore);
                buttonRow(card, restoreBtn);
            }
        }, failure -> {
            if (failure instanceof NativeApi.ResponseError missing && (missing.status == 404 || missing.status == 501)) {
                state.setText("当前服务器版本暂不支持独立报告归档管理");
            } else {
                state.setText(NativeActivity.error(failure));
            }
        });
    }

    private void shelfMove(String key, String action, String runId, String receipt, String revision, View btn) {
        if (!ParityLogic.isValidHex(key, 32)) {
            show(app, "无法操作", "归档任务编号格式无效");
            return;
        }
        btn.setEnabled(false);
        app.request(api -> api.write("POST", SHELF + "/" + key,
                        NativeApi.object("action", action, "run_id", runId,
                                "receipt_sha256", receipt, "revision", revision)),
                res -> {
                    boolean isArchived = res.optBoolean("archived");
                    android.widget.Toast.makeText(app,
                            isArchived ? "已归档，可在「已归档」中恢复" : "报告已恢复，可在「记录」查看",
                            android.widget.Toast.LENGTH_LONG).show();
                    report = null;
                    listPage = isArchived ? 2 : 0;
                    reopen();
                },
                err -> {
                    btn.setEnabled(true);
                    show(app, "archive".equals(action) ? "归档失败" : "恢复失败", NativeActivity.error(err));
                });
    }

    private void jobs(LinearLayout body, String last) {
        if (last != null) entry(body, "核对上次提交", "", () -> showTask(last));
        TextView state = app.hint("正在读取任务列表…");
        body.addView(state);
        app.request(api -> api.array("/v1/ui/backtest-tasks"), jobs -> {
            List<JSONObject> active = new ArrayList<>();
            List<JSONObject> recent = new ArrayList<>();
            for (int i = 0; i < jobs.length(); i++) {
                JSONObject job = jobs.optJSONObject(i);
                if (job == null) continue;
                if (List.of("accepted", "running", "publishing", "cancelling").contains(job.optString("state"))) {
                    active.add(job);
                } else if (recent.size() < 10) {
                    recent.add(job);
                }
            }
            state.setText(active.isEmpty() ? "暂无运行中的回测" : "运行中任务  " + active.size());
            for (JSONObject job : active) {
                String prog = job.isNull("progress") ? "" : " · " + job.optString("progress");
                entry(body, message(job, "strategy", "回测任务"), taskLabel(job.optString("state")) + prog,
                        () -> showTask(job.optString("key")));
            }
            if (!recent.isEmpty()) {
                section(body, "最近已结束任务");
                for (JSONObject job : recent) {
                    String extra = job.optBoolean("archived") ? " · 已归档" : "";
                    entry(body, message(job, "strategy", "回测任务"),
                            taskLabel(job.optString("state")) + extra, () -> showTask(job.optString("key")));
                }
            }
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private void openReport(JSONObject row) {
        creating = false;
        task = null;
        report = row;
        reportPage = 0;
        reopen();
    }

    private void showReport(LinearLayout body) {
        JSONObject visible = report;
        NativeBacktestReport content = new NativeBacktestReport(app, visible);
        section(body, NativeBacktestReport.title(visible));
        String runId = visible.optString("run_id", "");
        String receipt = visible.optString("receipt_sha256", "");
        body.addView(caption(app, NativeBacktestReport.window(visible)
                + (runId.length() >= 8 ? " · 编号 " + runId.substring(0, 8) : "")
                + (receipt.length() >= 8 ? " · 收据 " + receipt.substring(0, 8) : "")));
        tabs(body, new String[]{"收益分析", "逐日回放", "成交记录"}, reportPage, index -> {
            reportPage = index;
            reopen();
        });
        LinearLayout page = column(app);
        page.setPadding(0, dp(app, 13), 0, dp(app, 13));
        body.addView(page);
        if (reportPage != 0) content.records(page, reportPage == 2, 0);
        else {
            content.preview(page);
            LinearLayout options = row(app);
            if (content.ready()) options.addView(button(app, "对比报告", false, view -> content.compare()),
                    new LinearLayout.LayoutParams(0, -2, 1));
            options.addView(button(app, "再次回测", true, view -> {
                if (content.ready() && content.isWtpy()) app.request(api -> api.get(content.route("/wtpy") + "&limit=1"),
                        details -> {
                            if (content.matches(details)) reuse(visible, at(details, "provenance"));
                            else show(app, "再次回测", "报告已变化，请重新选择归档");
                        }, failure -> show(app, "再次回测", NativeActivity.error(failure)));
                else reuse(visible, new JSONObject());
            }), new LinearLayout.LayoutParams(0, -2, 1));
            body.addView(options);
            if (content.ready() && content.isWtpy()) {
                buttonRow(body, button(app, "用本次参数启动在线", false, view ->
                        app.request(api -> api.get(content.route("/wtpy") + "&limit=1"),
                                details -> {
                                    if (!content.matches(details)) {
                                        show(app, "启动在线", "报告已变化，请重新选择归档");
                                        return;
                                    }
                                    try {
                                        JSONObject draft = buildOnlineDraft(details);
                                        if (draft == null) {
                                            show(app, "启动在线", "当前报告缺少可复用的策略身份信息");
                                            return;
                                        }
                                        app.openStrategyLaunch(draft);
                                    } catch (JSONException err) {
                                        show(app, "启动在线", NativeActivity.error(err));
                                    }
                                }, failure -> show(app, "启动在线", NativeActivity.error(failure)))));
            }
            JSONObject shelfEntry = activeShelfByRun.get(runId);
            if (content.ready() && shelfEntry != null && !shelfEntry.optBoolean("archived")) {
                String shelfKey = shelfEntry.optString("key", "");
                String shelfRev = shelfEntry.optString("revision", "");
                if (ParityLogic.isValidHex(shelfKey, 32) && ParityLogic.isValidHex(shelfRev, 32)) {
                    buttonRow(body, button(app, "归档报告", false, view -> app.showDialog(new AlertDialog.Builder(app)
                            .setTitle("归档此回测报告？")
                            .setMessage("报告编号：" + runId + "\n归档后将移入「已归档」，可在两端随时恢复。")
                            .setNegativeButton("取消", null)
                            .setPositiveButton("确认归档", (d, w) -> shelfMove(shelfKey, "archive", runId, receipt, shelfRev, view)))));
                }
            }
        }
    }

    private void reuse(JSONObject report, JSONObject provenance) {
        JSONObject identity = at(at(report, "summary"), "strategy");
        newFor(identity.optString("id"), identity.optString("version"));
        if (!creating) { reopen(); return; }
        replayConfig = at(report, "configuration");
        replayOptions = provenance;
        reopen();
    }

    private static JSONObject buildOnlineDraft(JSONObject reportDetails) throws JSONException {
        JSONObject portfolio = reportDetails.optJSONObject("portfolio");
        if (portfolio != null && portfolio.optJSONObject("snapshot") != null) {
            JSONObject snap = portfolio.getJSONObject("snapshot");
            JSONObject draft = new JSONObject();
            draft.put("strategy", snap.optString("strategy", ""));
            draft.put("version", snap.optString("strategy_version", ""));
            if (snap.has("portfolio_id") && !snap.isNull("portfolio_id")) draft.put("group_id", snap.optString("portfolio_id"));
            if (snap.has("group_revision") && !snap.isNull("group_revision")) draft.put("group_revision", snap.optString("group_revision"));
            if (snap.has("instruments")) draft.put("instruments", snap.optJSONArray("instruments"));
            if (snap.has("benchmarks")) draft.put("benchmarks", snap.optJSONArray("benchmarks"));
            draft.put("parameters", snap.optJSONObject("parameters") != null ? snap.getJSONObject("parameters") : new JSONObject());
            JSONArray members = snap.optJSONArray("members");
            if (members != null && members.length() > 0) {
                JSONObject overrides = new JSONObject();
                for (int i = 0; i < members.length(); i++) {
                    JSONObject m = members.optJSONObject(i);
                    if (m == null) continue;
                    String mName = m.optString("instance_name", "");
                    if (mName.isBlank()) continue;
                    JSONObject ov = new JSONObject();
                    if (m.has("instruments")) ov.put("instruments", m.optJSONArray("instruments"));
                    if (m.has("benchmarks")) ov.put("benchmarks", m.optJSONArray("benchmarks"));
                    ov.put("parameters", m.optJSONObject("parameters") != null ? m.getJSONObject("parameters") : new JSONObject());
                    overrides.put(mName, ov);
                }
                if (overrides.length() > 0) draft.put("overrides", overrides);
            }
            return draft;
        }
        JSONObject strat = at(reportDetails, "strategy");
        String sid = strat.optString("id", "");
        if (sid.isBlank()) return null;
        JSONObject prov = at(reportDetails, "provenance");
        JSONObject draft = new JSONObject();
        draft.put("strategy", sid);
        draft.put("version", strat.optString("version", ""));
        if (prov.has("instruments")) draft.put("instruments", prov.optJSONArray("instruments"));
        if (prov.has("benchmarks")) draft.put("benchmarks", prov.optJSONArray("benchmarks"));
        draft.put("parameters", prov.optJSONObject("parameters") != null ? prov.getJSONObject("parameters") : new JSONObject());
        return draft;
    }

    private void create(LinearLayout body) {
        LinearLayout form = column(app);
        body.addView(form);
        TextView state = app.hint("正在核对可用策略…");
        body.addView(state);
        Button submit = button(app, "开始回测", true, view -> confirm(state, view));
        submit.setEnabled(false);
        body.addView(submit);
        app.request(api -> {
            JSONArray choices = api.array(JOBS);
            JSONObject groupsResp = null;
            try { groupsResp = api.get(GROUPS); }
            catch (NativeApi.ResponseError err) { if (err.status == 401) throw err; }
            return new Object[]{choices, groupsResp};
        }, bundle -> {
            JSONArray choices = (JSONArray) bundle[0];
            JSONObject groupsResp = (JSONObject) bundle[1];
            List<JSONObject> available = new ArrayList<>();
            Map<String, JSONObject> byId = new LinkedHashMap<>();
            for (int i = 0; i < choices.length(); i++) {
                JSONObject item = choices.optJSONObject(i);
                if (item != null) {
                    available.add(item);
                    byId.put(item.optString("id"), item);
                }
            }
            if (available.isEmpty()) { state.setText("当前没有可用的回测策略"); return; }

            // Collect CTA-eligible groups for joint backtest
            List<Map.Entry<String, JSONObject>> ctaGroups = new ArrayList<>();
            JSONObject groupsMap = groupsResp == null ? new JSONObject() : at(groupsResp, "groups");
            for (String gid : keys(groupsMap)) {
                JSONObject gDef = at(groupsMap, gid);
                if (!"wtpy".equals(NativeStrategyControlView.runtimeTag(gDef))) continue;
                String primaryId = message(gDef, "strategy", "");
                JSONObject pChoice = byId.get(primaryId);
                if (pChoice == null || !"cta".equals(message(pChoice, "engine", "")) || !"wtpy".equals(NativeStrategyControlView.runtimeTag(pChoice))) continue;
                boolean allCta = true;
                for (JSONObject m : rows(gDef, "members")) {
                    String mStrat = message(m, "strategy", primaryId);
                    if (mStrat.isBlank()) mStrat = primaryId;
                    JSONObject mc = byId.get(mStrat);
                    if (mc == null || !"cta".equals(message(mc, "engine", "")) || !"wtpy".equals(NativeStrategyControlView.runtimeTag(mc))) { allCta = false; break; }
                }
                if (allCta) ctaGroups.add(Map.entry(gid, gDef));
            }

            if (strategy == null && !preferredId.isBlank()) for (JSONObject choice : available) {
                if (preferredId.equals(choice.optString("id")) && preferredVersion.equals(choice.optString("strategy_version"))) {
                    applyChoice(choice);
                    applyReplay();
                    break;
                }
            }
            section(form, "策略与标的");
            LinearLayout scope = panel(form);
            String targetText = selectedGroupDef != null
                    ? "组合 [wtpy] · " + message(selectedGroupDef, "name", selectedGroupId) + " · " + selectedGroupId
                    : (strategy == null ? "请选择" : choiceLabel(strategy));
            entry(scope, "回测目标", targetText, () -> {
                List<String> labels = new ArrayList<>();
                for (JSONObject c : available) labels.add(choiceLabel(c));
                for (Map.Entry<String, JSONObject> g : ctaGroups) {
                    labels.add("组合 [wtpy] · " + message(g.getValue(), "name", g.getKey()) + " · " + g.getKey());
                }
                app.showDialog(new AlertDialog.Builder(app).setTitle("选择回测目标").setItems(labels.toArray(new String[0]), (dialog, index) -> {
                    replayConfig = null;
                    replayOptions = null;
                    replayApplied = false;
                    if (index < available.size()) {
                        selectedGroupId = "";
                        selectedGroupDef = null;
                        memberEdited.clear();
                        jointWeights.clear();
                        applyChoice(available.get(index));
                    } else {
                        Map.Entry<String, JSONObject> picked = ctaGroups.get(index - available.size());
                        selectedGroupId = picked.getKey();
                        selectedGroupDef = picked.getValue();
                        memberEdited.clear();
                        jointWeights.clear();
                        JSONObject primary = byId.get(selectedGroupDef.optString("strategy", ""));
                        if (primary != null) applyChoice(primary);
                        initJointWeights(selectedGroupDef);
                    }
                    reopen();
                }));
            });
            boolean configurable = strategy != null && strategy.has("parameters");
            if (configurable) {
                entry(scope, "交易标的", instruments.isBlank() ? "待填写" : instruments,
                        strategy.optBoolean("fixed_instruments") ? null : () -> symbols("交易标的", true));
                entry(scope, "业绩基准", benchmark.isBlank() ? "未设置" : benchmark, () -> symbols("业绩基准", false));
            }
            section(form, "回测区间");
            LinearLayout dates = panel(form);
            entry(dates, "开始日期", start.toString(), () -> chooseDate(true));
            entry(dates, "结束日期", end.toString(), () -> chooseDate(false));
            if (configurable) {
                section(form, "撮合设置");
                LinearLayout settings = panel(form);
                if (supportsSlippage()) entry(settings, "模拟滑点", slip + (units.equals("ticks") ? " 跳" : " 万分比"), this::slippage);
                if (at(strategy, "parameters").length() > 0) entry(settings, "策略参数", edited.isEmpty() ? "默认" : "已编辑", this::parameters);
            }
            if (selectedGroupDef != null && strategy != null) {
                section(form, "CTA 联合回测条件（本地 DSB）");
                LinearLayout joint = panel(form);
                EditText capEdit = app.field(joint, "模拟本金（元）", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                capEdit.setText(jointCapital);
                EditText commEdit = app.field(joint, "佣金（基点）", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                commEdit.setText(jointCommBps);
                EditText minFeeEdit = app.field(joint, "最低佣金（元）", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                minFeeEdit.setText(jointMinFee);
                EditText taxEdit = app.field(joint, "卖出税（基点）", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                taxEdit.setText(jointSellTaxBps);
                CheckBox allocBox = new CheckBox(app);
                allocBox.setText("指定成员模拟本金比例（勾选后计算成员收益率）");
                allocBox.setChecked(jointAllocate);
                joint.addView(allocBox);
                List<String> memberNames = jointMemberNames(selectedGroupDef);
                Map<String, EditText> weightEdits = new LinkedHashMap<>();
                for (String mn : memberNames) {
                    EditText we = app.field(joint, mn + " · 模拟权重", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                    we.setText(jointWeights.getOrDefault(mn, "1"));
                    we.setEnabled(jointAllocate);
                    weightEdits.put(mn, we);
                }
                allocBox.setOnCheckedChangeListener((btn, checked) -> {
                    jointAllocate = checked;
                    for (EditText we : weightEdits.values()) we.setEnabled(checked);
                });
                Runnable snapshotJoint = () -> {
                    jointCapital = capEdit.getText().toString().strip();
                    jointCommBps = commEdit.getText().toString().strip();
                    jointMinFee = minFeeEdit.getText().toString().strip();
                    jointSellTaxBps = taxEdit.getText().toString().strip();
                    jointAllocate = allocBox.isChecked();
                    for (Map.Entry<String, EditText> e : weightEdits.entrySet()) {
                        jointWeights.put(e.getKey(), e.getValue().getText().toString().strip());
                    }
                };
                List<JSONObject> memDefs = rows(selectedGroupDef, "members");
                if (!memDefs.isEmpty()) {
                    section(form, "成员参数覆盖");
                    LinearLayout mCard = panel(form);
                    for (JSONObject m : memDefs) {
                        String mn = m.optString("name", "");
                        String mStrat = message(m, "strategy", strategy.optString("id"));
                        if (mStrat.isBlank()) mStrat = strategy.optString("id");
                        JSONObject mc = byId.get(mStrat);
                        if (mc == null) continue;
                        entry(mCard, mn, memberEdited.containsKey(mn) ? "已编辑" : "默认", () -> {
                            snapshotJoint.run();
                            editMemberParameters(mn, m, mc);
                        });
                    }
                }
                submit.setOnClickListener(view -> {
                    snapshotJoint.run();
                    confirm(state, view);
                });
            }
            String hint = strategy == null ? (replayConfig == null ? "选择策略或 CTA 组合后核对历史回测参数" : "当前没有与原报告匹配的策略版本，请选择策略")
                    : message(strategy, "unavailable", replayApplied ? "已沿用报告区间及可复用参数，请核对其余默认值" : "仅运行历史回测");
            state.setText(submitError.isEmpty() ? hint : submitError);
            submit.setEnabled(strategy != null && strategy.isNull("unavailable"));
        }, failure -> state.setText(NativeActivity.error(failure)));
    }

    private List<String> jointMemberNames(JSONObject groupDef) {
        List<String> names = new ArrayList<>();
        names.add(groupDef.optString("strategy", strategy == null ? "" : strategy.optString("id")));
        for (JSONObject m : rows(groupDef, "members")) names.add(m.optString("name", ""));
        return names;
    }

    private void initJointWeights(JSONObject groupDef) {
        jointWeights.clear();
        List<JSONObject> mems = rows(groupDef, "members");
        boolean allHaveBudget = false;
        double primaryBudget = groupDef.optDouble("primary_budget", 0);
        if (Double.isFinite(primaryBudget) && primaryBudget > 0) {
            allHaveBudget = true;
            jointWeights.put(groupDef.optString("strategy", ""), String.valueOf(primaryBudget));
            for (JSONObject m : mems) {
                double mb = at(m, "parameters").optDouble("initial_cash", 0);
                if (!Double.isFinite(mb) || mb <= 0) allHaveBudget = false;
                else jointWeights.put(m.optString("name", ""), String.valueOf(mb));
            }
        }
        if (!allHaveBudget) {
            jointAllocate = false;
            for (String mn : jointMemberNames(groupDef)) jointWeights.put(mn, "1");
        } else {
            jointAllocate = true;
        }
    }

    private void editMemberParameters(String memberName, JSONObject memberDef, JSONObject memberChoice) {
        JSONObject fields = at(memberChoice, "parameters");
        Map<String, Object> curMap = new LinkedHashMap<>();
        JSONObject baseParams = at(memberDef, "parameters");
        for (String k : keys(baseParams)) curMap.put(k, baseParams.opt(k));
        if (memberEdited.containsKey(memberName)) curMap.putAll(memberEdited.get(memberName));
        openParamDialog("成员参数 · " + memberName, fields, curMap, replacement -> {
            memberEdited.put(memberName, replacement);
            reopen();
        });
    }

    private static String choiceLabel(JSONObject row) {
        String version = message(row, "strategy_version", "");
        return "[" + NativeStrategyControlView.runtimeTag(row) + "] " + row.optString("name", row.optString("id"))
                + (version.isBlank() ? "" : "  " + version);
    }

    private void applyChoice(JSONObject choice) {
        strategy = choice;
        preferredId = "";
        preferredVersion = "";
        resetDates();
        start = dateValue(choice.optString("start"), start);
        end = dateValue(choice.optString("end"), end);
        instruments = join(choice.optJSONArray("instruments"));
        benchmark = join(choice.optJSONArray("benchmarks"));
        slip = 0;
        units = "ticks";
        edited.clear();
    }

    private void applyReplay() {
        if (replayConfig == null) return;
        start = dateValue(NativeBacktestReport.day(replayConfig.optString("start")), start);
        end = dateValue(NativeBacktestReport.day(replayConfig.optString("end")), end);
        JSONArray replayInstruments = replayOptions.optJSONArray("instruments");
        if (!strategy.optBoolean("fixed_instruments") && replayInstruments != null && replayInstruments.length() > 0)
            instruments = join(replayInstruments);
        JSONArray replayBenchmarks = replayOptions.optJSONArray("benchmarks");
        if (replayBenchmarks != null) benchmark = join(replayBenchmarks);
        JSONObject archivedSlippage = at(replayOptions, "slippage");
        int oldSlip = archivedSlippage.optInt("value", -1);
        String oldUnit = archivedSlippage.optString("unit");
        if (supportsSlippage() && oldSlip >= 0 && (oldUnit.equals("ticks") || oldUnit.equals("bps"))) { slip = oldSlip; units = oldUnit; }
        JSONObject definitions = at(strategy, "parameters");
        JSONObject saved = at(replayOptions, "parameters");
        for (String key : keys(definitions)) {
            JSONObject field = at(definitions, key);
            Object value = saved.opt(key);
            if (!field.optBoolean("editable", true) || value == null) continue;
            String type = field.optString("type");
            if (type.equals("boolean") && value instanceof Boolean) edited.put(key, value);
            else if (type.equals("string") ? value instanceof String : value instanceof Number) {
                try { edited.put(key, parameter(String.valueOf(value), field)); }
                catch (IllegalArgumentException invalid) { /* Use the current manifest default for an incompatible value. */ }
            }
        }
        replayApplied = true;
    }

    private void resetDates() { end = LocalDate.now(ZoneId.of("Asia/Shanghai")); start = end.minusMonths(1); }
    private static LocalDate dateValue(String value, LocalDate fallback) {
        try { return LocalDate.parse(value); }
        catch (DateTimeParseException badDate) { return fallback; }
    }
    private void chooseDate(boolean from) {
        LocalDate date = from ? start : end;
        DatePickerDialog picker = new DatePickerDialog(app, (pickerView, year, month, day) -> {
            if (from) start = LocalDate.of(year, month + 1, day);
            else end = LocalDate.of(year, month + 1, day);
            reopen();
        }, date.getYear(), date.getMonthValue() - 1, date.getDayOfMonth());
        app.trackDialog(picker);
        picker.show();
    }

    private void symbols(String title, boolean instrument) {
        EditText input = new EditText(app);
        input.setSingleLine();
        input.setHint("多个证券使用逗号分隔");
        input.setText(instrument ? instruments : benchmark);
        app.showDialog(new AlertDialog.Builder(app).setTitle(title).setView(input).setNegativeButton("取消", null)
                .setPositiveButton("确定", (dialog, which) -> {
                    if (instrument) instruments = input.getText().toString();
                    else benchmark = input.getText().toString();
                    reopen();
                }));
    }

    private boolean supportsSlippage() { return strategy != null && "cta".equals(strategy.optString("engine")); }
    private void slippage() {
        LinearLayout group = column(app);
        group.setPadding(dp(app, 20), 0, dp(app, 20), 0);
        EditText count = app.field(group, "滑点值", InputType.TYPE_CLASS_NUMBER);
        count.setText(String.valueOf(slip));
        CheckBox bp = new CheckBox(app);
        bp.setText("以万分比计（默认按跳数）");
        bp.setChecked(units.equals("bps"));
        group.addView(bp);
        AlertDialog dialog = new AlertDialog.Builder(app).setTitle("模拟滑点").setView(group)
                .setNegativeButton("取消", null).setPositiveButton("确定", null).create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(view -> {
            try { slip = Integer.parseInt(count.getText().toString()); if (slip < 0) throw new NumberFormatException(); }
            catch (NumberFormatException invalid) { count.setError("请输入有效的非负整数"); return; }
            units = bp.isChecked() ? "bps" : "ticks";
            dialog.dismiss();
            reopen();
        }));
        app.trackDialog(dialog);
        dialog.show();
    }

    private void parameters() {
        openParamDialog("策略参数", at(strategy, "parameters"), edited, replacement -> {
            edited.clear();
            edited.putAll(replacement);
            reopen();
        });
    }

    private void openParamDialog(String titleText, JSONObject fields, Map<String, Object> currentValues,
                                 java.util.function.Consumer<Map<String, Object>> onApply) {
        Map<String, Object> selectedOptions = new LinkedHashMap<>();
        Map<String, View> controls = new LinkedHashMap<>();
        LinearLayout pane = column(app);
        pane.setPadding(dp(app, 20), 0, dp(app, 20), 0);
        for (String key : keys(fields)) {
            JSONObject spec = at(fields, key);
            boolean editable = spec.optBoolean("editable", true);
            Object rawValue = currentValues.getOrDefault(key, spec.opt("default"));
            Object value = rawValue == JSONObject.NULL ? null : rawValue;
            String title = message(spec, "label", key);
            if (!editable) { entry(pane, title, value == null ? "—" : String.valueOf(value), null); continue; }
            JSONArray opts = spec.optJSONArray("options");
            if (opts != null && opts.length() > 0) {
                selectedOptions.put(key, value);
                TextView[] holder = new TextView[1];
                LinearLayout pick = row(app);
                pick.setMinimumHeight(dp(app, 48));
                pick.addView(label(app, title, 14, MUTED, false), new LinearLayout.LayoutParams(0, -2, 1));
                TextView valView = label(app, value == null ? "—" : String.valueOf(value), 14, INK, true);
                holder[0] = valView;
                pick.addView(valView);
                String[] optLabels = new String[opts.length()];
                for (int i = 0; i < opts.length(); i++) optLabels[i] = String.valueOf(opts.opt(i));
                action(pick, title, v -> app.showDialog(new AlertDialog.Builder(app).setTitle(title)
                        .setItems(optLabels, (d, idx) -> {
                            Object chosen = opts.opt(idx);
                            selectedOptions.put(key, chosen);
                            holder[0].setText(String.valueOf(chosen));
                        })));
                pane.addView(pick);
            } else if ("boolean".equals(spec.optString("type"))) {
                CheckBox check = new CheckBox(app);
                check.setText(title);
                check.setChecked(Boolean.TRUE.equals(value));
                pane.addView(check);
                controls.put(key, check);
            } else {
                EditText edit = app.field(pane, title, "string".equals(spec.optString("type")) ? InputType.TYPE_CLASS_TEXT
                        : InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_SIGNED | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                edit.setText(value == null ? "" : String.valueOf(value));
                controls.put(key, edit);
            }
        }
        ScrollView scroll = new ScrollView(app);
        scroll.addView(pane);
        AlertDialog dialog = new AlertDialog.Builder(app).setTitle(titleText).setView(scroll)
                .setNegativeButton("取消", null).setPositiveButton("应用", null).create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(view -> {
            Map<String, Object> replacement = new LinkedHashMap<>(selectedOptions);
            for (Map.Entry<String, View> item : controls.entrySet()) {
                String key = item.getKey();
                if (item.getValue() instanceof CheckBox check) replacement.put(key, check.isChecked());
                else if (item.getValue() instanceof EditText edit) {
                    JSONObject spec = at(fields, key);
                    String typed = edit.getText().toString().strip();
                    try { replacement.put(key, parameter(typed, spec)); }
                    catch (IllegalArgumentException invalid) { edit.setError("请核对参数类型及允许范围"); return; }
                }
            }
            dialog.dismiss();
            onApply.accept(replacement);
        }));
        app.trackDialog(dialog);
        dialog.show();
    }

    private static Object parameter(String value, JSONObject spec) {
        String type = spec.optString("type");
        if (type.equals("string")) {
            if (value.isBlank()) {
                Object def = spec.opt("default");
                if (def != null && def != JSONObject.NULL && "".equals(String.valueOf(def))) return "";
                throw new IllegalArgumentException();
            }
            return value;
        }
        if (value.isBlank()) throw new IllegalArgumentException();
        double number = Double.parseDouble(value);
        if (!Double.isFinite(number) || number < spec.optDouble("min", Double.NEGATIVE_INFINITY)
                || number > spec.optDouble("max", Double.POSITIVE_INFINITY)) throw new IllegalArgumentException();
        if (type.equals("integer")) {
            if (number != Math.rint(number) || Math.abs(number) > 9_007_199_254_740_991d) throw new IllegalArgumentException();
            return (long) number;
        }
        return number;
    }

    private static String join(JSONArray items) {
        List<String> values = new ArrayList<>();
        if (items != null) for (int i = 0; i < items.length(); i++) values.add(items.optString(i));
        return String.join(", ", values);
    }
    private static JSONArray codes(String input) {
        JSONArray result = new JSONArray();
        for (String item : input.split("[,，]")) if (!item.isBlank()) result.put(item.strip());
        return result;
    }

    private void confirm(TextView state, View button) {
        if (strategy == null || !strategy.isNull("unavailable") || start.isAfter(end)) {
            state.setText("请核对策略及日期顺序"); return;
        }
        try {
            JSONObject body = NativeApi.object("strategy", strategy.getString("id"), "strategy_version", strategy.opt("strategy_version"),
                    "start", start.toString(), "end", end.toString());
            if (strategy.has("parameters")) {
                JSONArray symbols = codes(instruments);
                if (symbols.length() == 0) { state.setText("请输入有效的交易标的"); return; }
                JSONObject parameters = new JSONObject();
                JSONObject definitions = at(strategy, "parameters");
                for (String name : keys(definitions)) parameters.put(name, edited.getOrDefault(name, at(definitions, name).opt("default")));
                body.put("parameters", parameters);
                body.put("instruments", symbols);
                body.put("benchmarks", codes(benchmark));
                if (supportsSlippage()) body.put("slippage", NativeApi.object("value", slip, "unit", units));
            }
            if (selectedGroupDef != null) {
                double cap = Double.parseDouble(jointCapital);
                if (!Double.isFinite(cap) || cap <= 0 || Math.abs(Math.rint(cap * 100.0) - cap * 100.0) > 1e-6) {
                    state.setText("请输入大于 0、最多两位小数的模拟本金");
                    return;
                }
                double commBps = Double.parseDouble(jointCommBps.isBlank() ? "0" : jointCommBps);
                double minFee = Double.parseDouble(jointMinFee.isBlank() ? "0" : jointMinFee);
                double taxBps = Double.parseDouble(jointSellTaxBps.isBlank() ? "0" : jointSellTaxBps);
                if (!Double.isFinite(commBps) || commBps < 0 || !Double.isFinite(minFee) || minFee < 0 || !Double.isFinite(taxBps) || taxBps < 0) {
                    state.setText("费率须为非负数");
                    return;
                }
                body.put("group_id", selectedGroupId);
                body.put("group_revision", selectedGroupDef.optString("revision", ""));
                body.put("initial_capital", Math.rint(cap * 100.0) / 100.0);
                body.put("fees", NativeApi.object("commission_bps", commBps, "minimum_fee", minFee, "sell_tax_bps", taxBps));
                body.put("data_source", "wt_local");
                if (jointAllocate) {
                    JSONObject wObj = new JSONObject();
                    for (String mn : jointMemberNames(selectedGroupDef)) {
                        double w = Double.parseDouble(jointWeights.getOrDefault(mn, "1"));
                        if (!Double.isFinite(w) || w <= 0) { state.setText(mn + " 模拟权重须大于 0"); return; }
                        wObj.put(mn, w);
                    }
                    body.put("weights", wObj);
                }
                JSONObject ovObj = new JSONObject();
                for (JSONObject m : rows(selectedGroupDef, "members")) {
                    String mn = m.optString("name", "");
                    if (memberEdited.containsKey(mn)) {
                        ovObj.put(mn, NativeApi.object("parameters", new JSONObject(memberEdited.get(mn))));
                    }
                }
                if (ovObj.length() > 0) body.put("overrides", ovObj);
            }
            String targetLabel = selectedGroupDef != null
                    ? "组合 [wtpy] · " + message(selectedGroupDef, "name", selectedGroupId)
                    : choiceLabel(strategy);
            String confirmation = targetLabel + "\n" + start + " 至 " + end + "\n"
                    + (instruments.isBlank() ? "" : "标的  " + instruments + "\n")
                    + (selectedGroupDef != null ? "模拟本金  " + jointCapital + " 元（本地 DSB）\n" : "")
                    + "仅运行历史回测";
            app.showDialog(new AlertDialog.Builder(app).setTitle("确认开始回测").setMessage(confirmation).setNegativeButton("取消", null)
                    .setPositiveButton("确认运行回测", (dialog, which) -> submit(state, button, body)));
        } catch (NumberFormatException badNum) { state.setText("请检查模拟本金、费率或权重数值"); }
        catch (JSONException invalid) { state.setText("本次回测参数不完整"); }
    }

    private void submit(TextView state, View button, JSONObject body) {
        Pending previous = pending();
        if (previous != null) { showTask(previous.id()); return; }
        Pending submission = new Pending(UUID.randomUUID().toString(), body);
        if (!send(submission, true)) { state.setText(submitError); return; }
        button.setEnabled(false);
        showTask(submission.id());
    }

    @SuppressLint("ApplySharedPref") // Only send once the task identity and body have been persisted.
    private boolean persist(Pending submission) {
        String journal = new JSONObject(java.util.Map.of("id", submission.id(), "body", submission.body())).toString();
        return app.getPreferences(Context.MODE_PRIVATE).edit().putString(storageKey(), submission.id())
                .putString(pendingKey(), journal).commit();
    }

    private boolean send(Pending submission, boolean initial) {
        if (sending != null) { submitError = "本次回测仍在提交，请稍后核对"; return false; }
        // Android may update its in-memory preferences even if writing them to disk failed.
        if (!persist(submission)) { submitError = "无法保存本次回测编号，发送前请重试"; return false; }
        String id = submission.id();
        sending = id;
        submitError = "";
        app.requestForSession(api -> api.write("PUT", JOBS + "/" + id, submission.body()), response -> {
            if (id.equals(sending)) sending = null;
            if (id.equals(response.optString("key"))) resolve(id, true);
            if (id.equals(task)) app.refreshBacktest();
        }, failure -> {
            if (!id.equals(sending)) return;
            sending = null;
            submitError = NativeActivity.error(failure);
            if (initial && failure instanceof NativeApi.ResponseError rejected
                    && (rejected.status == 400 || rejected.status == 403 || rejected.status == 422
                        || rejected.code.equals("admission_paused") || rejected.code.equals("strategy_version_unavailable"))
                    && resolve(id, false) && id.equals(task)) {
                task = null;
                creating = true;
                app.refreshBacktest();
            } else if (id.equals(task)) app.refreshBacktest();
        });
        return true;
    }

    @SuppressLint("ApplySharedPref") // Releasing the journal must be durable before a new UUID may be used.
    private boolean resolve(String id, boolean accepted) {
        Pending stored = pending();
        if (stored == null || !stored.id().equals(id)) return false;
        android.content.SharedPreferences.Editor editor = app.getPreferences(Context.MODE_PRIVATE).edit().remove(pendingKey());
        if (!accepted) editor.remove(storageKey());
        if (editor.commit()) return true;
        // A failed commit can still update the in-memory preferences. Reinstall the pending entry before proceeding.
        if (!persist(stored)) {
            submitError = "无法确认本地任务记录已保存，仍可核对原任务";
        }
        return false;
    }

    private void showTask(String id) {
        if (!id.matches("[0-9a-f-]{36}")) return;
        task = id;
        report = null;
        creating = false;
        reopen();
    }

    private void task(LinearLayout body) {
        String id = task;
        LinearLayout card = panel(body);
        card.addView(caption(app, "任务编号  " + id));
        TextView state = app.hint(id.equals(sending) ? "正在提交并核对本次任务…" : "正在核对回测任务…");
        card.addView(state);
        Button stop = button(app, "取消回测", false, ignored -> app.showDialog(new AlertDialog.Builder(app)
                .setTitle("取消此回测？").setNegativeButton("返回", null)
                .setPositiveButton("确认取消", (dialog, which) -> {
                    JSONObject empty = new JSONObject();
                    app.request(api -> api.write("POST", "/v1/ui/backtest-tasks/" + id + "/cancel", empty),
                            result -> showTask(id), failure -> state.setText(NativeActivity.error(failure)));
                })));
        stop.setEnabled(false);
        card.addView(button(app, "刷新任务", false, ignored -> showTask(id)));
        card.addView(stop);
        app.request(api -> api.get(JOBS + "/" + id), data -> {
            if (!id.equals(data.optString("key"))) { state.setText("返回的任务编号与请求不一致"); return; }
            if (id.equals(sending)) sending = null;
            resolve(id, true);
            String value = data.optString("state");
            state.setText(taskLabel(value) + (data.isNull("message") ? "" : "\n" + data.optString("message")));
            stop.setEnabled("accepted".equals(value) || "running".equals(value));
            String run = data.optString("run_id", "");
            if (data.optBoolean("archived")) {
                warningBanner(card, "报告已归档", "该任务结果已移入归档管理，可在「已归档」中恢复。", AMBER);
                buttonRow(card, button(app, "前往已归档", true, view -> {
                    task = null;
                    listPage = 2;
                    reopen();
                }));
            } else if ("completed".equals(value) && run.matches("[a-f0-9]{32}")) {
                card.addView(caption(app, "报告编号：" + run));
                card.addView(button(app, "查看本次报告", true,
                        view -> app.request(api -> {
                            JSONObject index = api.get(ARCHIVE);
                            JSONObject shelf = null;
                            try { shelf = api.get(SHELF); }
                            catch (NativeApi.ResponseError err) { if (err.status == 401) throw err; }
                            return new Object[]{index, shelf};
                        }, bundle -> {
                            JSONObject index = (JSONObject) bundle[0];
                            JSONObject shelf = (JSONObject) bundle[1];
                            activeShelfByRun.clear();
                            if (shelf != null) {
                                for (JSONObject item : rows(shelf, "items")) {
                                    if (!item.optBoolean("archived")) {
                                        String rid = item.optString("run_id", "");
                                        if (!rid.isBlank()) activeShelfByRun.put(rid, item);
                                    }
                                }
                            }
                            for (JSONObject row : rows(index, "runs")) if (run.equals(row.optString("run_id"))) { openReport(row); return; }
                            state.setText("任务已完成，报告目录暂未收录本次结果");
                        }, failure -> state.setText(NativeActivity.error(failure)))));
            }
        }, failure -> {
            Pending pending = pending();
            if (pending == null || !pending.id().equals(id)) {
                state.setText(NativeActivity.error(failure));
            } else if (sending != null) {
                state.setText("正在提交并核对本次任务…");
            } else if (failure instanceof NativeApi.ResponseError missing && missing.code.equals("task_not_found")) {
                state.setText((submitError.isEmpty() ? "" : submitError + "。") + "暂未查到本次任务，可使用原编号核对或重试。");
                card.addView(button(app, "按原编号重试", true, view -> {
                    send(pending, false);
                    reopen();
                }));
            } else state.setText(NativeActivity.error(failure) + "。本次任务编号已保留，请重新核对。");
        });
    }

    private static String taskLabel(String value) {
        return switch (value) {
            case "accepted" -> "已受理"; case "running" -> "运行中"; case "publishing" -> "正在生成报告";
            case "completed" -> "已完成"; case "failed" -> "失败"; case "cancelling" -> "正在取消";
            case "cancelled" -> "已取消"; default -> "状态待核对";
        };
    }

    private void reopen() { app.touchSession(); app.open(NativeActivity.Tab.BACKTEST); }
}
