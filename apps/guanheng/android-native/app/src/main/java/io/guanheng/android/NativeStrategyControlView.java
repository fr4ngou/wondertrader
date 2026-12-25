package io.guanheng.android;

import android.annotation.SuppressLint;
import android.app.AlertDialog;
import android.content.Context;
import android.net.Uri;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

/** Authorized strategy group selection, CRUD, schedules, start preview/confirm, stop/force-stop & op recovery. */
final class NativeStrategyControlView {
    private static final String CONTROL = "/v1/ui/strategy-control";
    private static final String GROUPS = "/v1/ui/strategy-control/groups";
    private static final String DRAFTS = "/v1/ui/strategy-control/drafts";
    private static final String RESOLVE = "/v1/ui/strategy-control/resolve";
    private static final String PREVIEW = "/v1/ui/strategy-control/preview";
    private static final String OPS = "/v1/ui/strategy-control/operations/";
    private static final String[] WEEKDAY_LABELS = {"日", "一", "二", "三", "四", "五", "六"};

    private record PendingOp(String operationId, String groupId, String action, String runId,
                             String summary, boolean stopTimeout, String fallbackTimeoutOpId) { }

    private record StartDraft(String groupId, String strategyId, String version, String runtime,
                              String entry, String entrypoint, List<String> instruments,
                              List<String> benchmarks, JSONObject parameters, JSONObject target,
                              String groupRevision, Map<String, String> diffs,
                              boolean reuseRegistration) { }

    private final NativeActivity app;
    private final NativeStrategyScreen parent;
    private final String tabId = UUID.randomUUID().toString();
    private String selectedGroup = "";
    private boolean standaloneLaunch;
    private JSONObject controlData;
    private JSONObject groupsData;
    private JSONObject draftsData;
    private String groupsError = "";
    private boolean editingGroup;
    private boolean creatingGroup;
    private String editSlot = "";
    private String editRevision = "";
    private String editName = "";
    private String editStrategyId = "";
    private String editWeekdays = "0111110";
    private String editStart = "";
    private String editStop = "";
    private boolean editGuard;
    private final List<JSONObject> editMembers = new ArrayList<>();

    private boolean reuseRegistration;
    private boolean launchDefaultsLoaded;
    private boolean launchInstrumentsFromDraft;
    private boolean launchBenchmarksFromDraft;
    private boolean pendingApplyGroupDraft;
    private String draftExpectedVersion = "";
    private String draftExpectedGroupRev = "";
    private String launchStrategyId = "";
    private String launchInstruments = "";
    private String launchBenchmarks = "";
    private final Map<String, Object> launchParams = new LinkedHashMap<>();
    private final Map<String, JSONObject> memberLaunchOverrides = new LinkedHashMap<>();
    private StartDraft startDraft;
    private JSONObject serverPreview;
    private JSONObject serverPreviewBody;
    private String serverPreviewOpId = "";
    private String serverPreviewDiffNote = "";
    private final Map<String, String> takeoverInputs = new LinkedHashMap<>();
    private boolean liveConfirmed;
    private boolean pollStoppedOnError;
    private String sendingOpId;
    private String lastOpMessage = "";
    private JSONObject lastOpState;

    NativeStrategyControlView(NativeActivity app, NativeStrategyScreen parent) {
        this.app = app;
        this.parent = parent;
    }

    String selectedGroupId() {
        if (!selectedGroup.isBlank()) return selectedGroup;
        return controlData == null ? "" : message(controlData, "group_id", "");
    }

    boolean hasSubpage() { return editingGroup || startDraft != null || serverPreview != null; }

    String subpageTitle() {
        if (editingGroup) return creatingGroup ? "新建策略组合" : "编辑策略组合";
        return "预览启动策略";
    }

    boolean back() {
        if (serverPreview != null) { serverPreview = null; serverPreviewBody = null; serverPreviewOpId = ""; takeoverInputs.clear(); liveConfirmed = false; return true; }
        if (startDraft != null) { startDraft = null; liveConfirmed = false; return true; }
        if (editingGroup) { editingGroup = false; return true; }
        return false;
    }

    void openWithDraft(JSONObject draft) {
        if (draft == null) return;
        editingGroup = false;
        startDraft = null;
        serverPreview = null;
        serverPreviewBody = null;
        serverPreviewOpId = "";
        takeoverInputs.clear();
        reuseRegistration = false;
        String gid = draft.optString("group_id", "");
        if (!gid.isBlank()) {
            selectedGroup = gid;
            standaloneLaunch = false;
        } else {
            standaloneLaunch = true;
        }
        launchStrategyId = draft.optString("strategy", "");
        draftExpectedVersion = draft.optString("version", "");
        draftExpectedGroupRev = draft.optString("group_revision", "");
        pendingApplyGroupDraft = false;
        launchInstrumentsFromDraft = draft.has("instruments") && !draft.isNull("instruments");
        launchBenchmarksFromDraft = draft.has("benchmarks") && !draft.isNull("benchmarks");
        launchInstruments = launchInstrumentsFromDraft ? joinArray(draft.optJSONArray("instruments")) : "";
        launchBenchmarks = launchBenchmarksFromDraft ? joinArray(draft.optJSONArray("benchmarks")) : "";
        launchDefaultsLoaded = launchInstrumentsFromDraft && launchBenchmarksFromDraft;
        launchParams.clear();
        JSONObject p = draft.optJSONObject("parameters");
        if (p != null) for (String k : keys(p)) launchParams.put(k, p.opt(k));
        loadOverridesFromJson(draft.optJSONObject("overrides"));
    }

    private void loadOverridesFromJson(JSONObject ovs) {
        memberLaunchOverrides.clear();
        if (ovs == null) return;
        for (String mn : keys(ovs)) {
            JSONObject src = ovs.optJSONObject(mn);
            if (src == null) continue;
            JSONObject clean = new JSONObject();
            try {
                if (src.has("instruments") && !src.isNull("instruments")) {
                    clean.put("instruments", new JSONArray(src.optJSONArray("instruments").toString()));
                }
                if (src.has("benchmarks") && !src.isNull("benchmarks")) {
                    clean.put("benchmarks", new JSONArray(src.optJSONArray("benchmarks").toString()));
                }
                JSONObject mp = src.optJSONObject("parameters");
                if (mp != null) clean.put("parameters", copyJson(mp));
            } catch (JSONException ignored) { }
            if (clean.length() > 0) memberLaunchOverrides.put(mn, clean);
        }
    }

    private JSONObject buildOverridesJson() throws JSONException {
        JSONObject out = new JSONObject();
        for (Map.Entry<String, JSONObject> entry : memberLaunchOverrides.entrySet()) {
            out.put(entry.getKey(), copyJson(entry.getValue()));
        }
        return out;
    }

    void render(LinearLayout body) {
        if (editingGroup) { renderGroupEditor(body); return; }
        if (serverPreview != null) { renderServerPreview(body); return; }
        if (startDraft != null) { renderStartPreview(body); return; }

        TextView status = app.hint("正在读取策略组与运行状态…");
        body.addView(status);
        String groupQuery = selectedGroup.isBlank() ? "" : "?group_id=" + Uri.encode(selectedGroup);
        app.request(api -> {
            JSONObject control = api.get(CONTROL + groupQuery);
            JSONObject groups = null;
            JSONObject drafts = null;
            String gErr = "";
            try { groups = api.get(GROUPS); }
            catch (NativeApi.ResponseError err) {
                if (err.status == 401) throw err;
                gErr = err.getMessage();
            }
            try { drafts = api.get(DRAFTS); }
            catch (NativeApi.ResponseError err) {
                if (err.status == 401) throw err;
            }
            return new Object[]{control, groups, drafts, gErr};
        }, bundle -> {
            body.removeView(status);
            controlData = (JSONObject) bundle[0];
            groupsData = (JSONObject) bundle[1];
            draftsData = (JSONObject) bundle[2];
            groupsError = (String) bundle[3];
            String activeGroup = message(controlData, "group_id", "");
            if (selectedGroup.isBlank() && !activeGroup.isBlank()) selectedGroup = activeGroup;
            renderLoaded(body);
        }, failure -> {
            status.setText(NativeActivity.error(failure));
            PendingOp saved = readPending(selectedGroupId());
            if (saved != null) renderPendingOpCard(body, saved);
        });
    }

    private void renderLoaded(LinearLayout body) {
        String groupId = selectedGroupId();
        JSONObject groupsMap = at(groupsData, "groups");
        JSONObject groupDef = groupId.isBlank() ? new JSONObject() : at(groupsMap, groupId);
        JSONObject currentRun = at(controlData, "current_run");
        String runState = message(currentRun, "state", "unregistered");
        boolean enabled = controlData.optBoolean("enabled");
        boolean startEnabled = controlData.optBoolean("start_enabled");
        boolean stopEnabled = controlData.optBoolean("stop_enabled");
        String blocker = controlData.isNull("start_blocker") ? "" : controlData.optString("start_blocker", "");

        if (!blocker.isBlank()) {
            warningBanner(body, "当前暂不可启动新策略", blocker, AMBER);
        }
        if (!groupsError.isBlank()) {
            body.addView(app.hint("组合管理暂不可用：" + groupsError));
        }

        // Group selector & status summary
        section(body, "当前策略组");
        LinearLayout groupCard = panel(body);
        LinearLayout head = row(app);
        String gTitle = groupDef.length() > 0 ? message(groupDef, "name", groupId) : (groupId.isBlank() ? "未选择策略组" : groupId);
        head.addView(label(app, gTitle, 18, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
        if (groupDef.optBoolean("armed")) head.addView(badge(app, "已布防", DOWN));
        else head.addView(badge(app, enabled ? "可控" : "只读", enabled ? ACCENT : MUTED));
        groupCard.addView(head);
        if (!groupId.isBlank()) groupCard.addView(caption(app, "组编号：" + groupId));
        String alert = groupDef.isNull("alert") ? "" : groupDef.optString("alert", "");
        if (!alert.isBlank()) warningBanner(groupCard, "定时/守护告警", alert, AMBER);
        if (groupDef.length() > 0) {
            String sched = formatSchedule(groupDef);
            if (!sched.isBlank()) groupCard.addView(caption(app, sched));
        }
        List<String> allGroups = collectGroupIds(groupsMap, groupId);
        List<String> freeSlots = collectFreeSlots(groupsData);
        boolean groupStopped = "stopped".equals(runState) || "unregistered".equals(runState);

        Button switchBtn = button(app, allGroups.size() > 1 ? "切换组 (" + allGroups.size() + ")" : "切换组",
                false, v -> chooseGroup(allGroups, groupsMap, rows(controlData, "strategies")));
        switchBtn.setEnabled(allGroups.size() > 1);
        Button createBtn = button(app, "新建组合", false, v -> startCreateGroup(freeSlots));
        createBtn.setEnabled(enabled && !freeSlots.isEmpty());
        buttonRow(groupCard, switchBtn, createBtn);
        if (groupDef.length() > 0) {
            Button editBtn = button(app, "编辑组合", false, v -> startEditGroup(groupId, groupDef));
            editBtn.setEnabled(enabled && groupStopped);
            Button delBtn = button(app, "删除组合", false, v -> confirmDeleteGroup(groupId, groupDef));
            delBtn.setEnabled(enabled && groupStopped);
            buttonRow(groupCard, editBtn, delBtn);
        }

        // Pending async operation recovery card
        PendingOp pending = readPending(groupId);
        if (pending != null) {
            renderPendingOpCard(body, pending);
        }

        // Current run summary card
        section(body, "运行摘要");
        LinearLayout runCard = panel(body);
        entry(runCard, "运行状态", runStateLabel(runState), null);
        if (currentRun.length() > 0) {
            String runId = currentRun.isNull("run_id") ? "" : currentRun.optString("run_id", "");
            if (!runId.isBlank()) entry(runCard, "运行编号", runId, () -> copyableDialog("运行编号", runId));
            entry(runCard, "策略", message(currentRun, "strategy_id", "—"), null);
            entry(runCard, "策略版本", message(currentRun, "strategy_version", "—"), null);
            String execMode = currentRun.isNull("execution_mode") ? "" : currentRun.optString("execution_mode", "");
            if (!execMode.isBlank()) entry(runCard, "交易路由", executionModeLabel(execMode), null);
            String launchSrc = currentRun.isNull("launch_source") ? "" : currentRun.optString("launch_source", "");
            if (!launchSrc.isBlank()) entry(runCard, "启动来源", launchSrc, null);
            entry(runCard, "观测时间", message(currentRun, "observed_at", "—").replace('T', ' '), null);
            String lastError = currentRun.isNull("last_error") ? "" : currentRun.optString("last_error", "");
            if (!lastError.isBlank()) warningBanner(runCard, "最近错误", lastError, RED);
            JSONObject report = at(currentRun, "report");
            String tradeReason = report.isNull("trade_channel_reason") ? "" : report.optString("trade_channel_reason", "");
            if (!tradeReason.isBlank()) runCard.addView(app.hint("交易通道：" + tradeReason));
            if (currentRun.optBoolean("target_conflict")) {
                warningBanner(runCard, "目标冲突", "服务端检测到目标配置冲突，请先在服务端核查后再操作。", RED);
            }
            boolean running = !groupStopped && !runId.isBlank() && !currentRun.optBoolean("target_conflict");
            if (stopEnabled && running) {
                Button stopBtn = button(app, "停止策略组", false, v -> confirmStop(groupId, runId));
                stopBtn.setEnabled(pending == null && sendingOpId == null);
                buttonRow(runCard, stopBtn);
            }
        } else {
            runCard.addView(app.hint("当前策略组未登记运行记录"));
        }

        // Quick monitor / logs / allocation / filters tools
        section(body, "观测与辅助工具");
        LinearLayout tools = panel(body);
        buttonRow(tools,
                button(app, "运行日志", false, v -> parent.openMonitor(NativeStrategyMonitorView.logs(app, groupId))),
                button(app, "运行监控", false, v -> parent.openMonitor(NativeStrategyMonitorView.monitor(app, groupId))));
        String activeStratId = currentRun.isNull("strategy_id") ? message(groupDef, "strategy", "") : currentRun.optString("strategy_id", "");
        buttonRow(tools,
                button(app, "分账预览", false, v -> parent.openMonitor(NativeStrategyMonitorView.allocation(app, groupId, activeStratId))),
                button(app, "过滤器", false, v -> parent.openMonitor(NativeStrategyMonitorView.filters(app, groupId))));

        // Launch configuration panel (when stopped/unregistered, or standalone auto-create mode)
        if ((groupStopped || standaloneLaunch) && startEnabled) {
            renderLaunchForm(body, groupId, groupDef, currentRun, pending != null);
        } else if (groupStopped && !startEnabled && blocker.isBlank()) {
            JSONObject caps = app.capabilities();
            String permReason = message(at(at(caps, "permissions"), "strategy"), "reason", "");
            if (!permReason.isBlank()) body.addView(app.hint("启动未启用：" + permReason));
        }
    }

    private void renderLaunchForm(LinearLayout body, String groupId, JSONObject groupDef, JSONObject currentRun, boolean hasPending) {
        List<JSONObject> choices = rows(controlData, "strategies");
        if (choices.isEmpty()) return;
        section(body, "配置并预览启动");
        LinearLayout form = panel(body);
        boolean canReuse = "stopped".equals(currentRun.optString("state")) && at(currentRun, "settings").length() > 0;
        if (canReuse) {
            CheckBox reuseBox = new CheckBox(app);
            reuseBox.setText("复用已有登记参数与标的");
            reuseBox.setChecked(reuseRegistration);
            reuseBox.setOnCheckedChangeListener((btn, checked) -> {
                reuseRegistration = checked;
                if (checked) {
                    launchStrategyId = currentRun.optString("strategy_id", "");
                    JSONObject settings = at(currentRun, "settings");
                    launchInstruments = joinArray(settings.optJSONArray("instruments"));
                    launchBenchmarks = joinArray(settings.optJSONArray("benchmarks"));
                    launchParams.clear();
                    JSONObject sp = at(settings, "parameters");
                    for (String k : keys(sp)) launchParams.put(k, sp.opt(k));
                }
                parent.renderAgain();
            });
            form.addView(reuseBox);
        } else {
            reuseRegistration = false;
        }

        if (!standaloneLaunch && groupDef.length() == 0 && !selectedGroup.isBlank()) {
            standaloneLaunch = true;
            selectedGroup = "";
            memberLaunchOverrides.clear();
            draftExpectedGroupRev = "";
            warningBanner(form, "原策略组合不存在", "报告关联的组合已删除，已切换为单策略启动。", AMBER);
            groupId = "";
        }

        if (launchStrategyId.isBlank()) {
            String pref = message(groupDef, "strategy", message(currentRun, "strategy_id", ""));
            if (!pref.isBlank()) launchStrategyId = pref;
            else launchStrategyId = choices.get(0).optString("id");
        }
        JSONObject selectedChoice = findChoice(choices, launchStrategyId);
        if (selectedChoice == null) {
            if (reuseRegistration) {
                reuseRegistration = false;
                launchInstruments = "";
                launchBenchmarks = "";
                launchParams.clear();
                warningBanner(form, "无法复用已有登记",
                        "原登记策略（" + launchStrategyId + "）当前不可用或版本已变化，请重新选择策略并核对参数。", AMBER);
            }
            selectedChoice = choices.get(0);
            launchStrategyId = selectedChoice.optString("id");
        }
        JSONObject choice = selectedChoice;
        if (pendingApplyGroupDraft && groupDef.length() > 0) {
            pendingApplyGroupDraft = false;
            applySavedDraftIfMatching(choice, groupDef);
        }
        if (!launchDefaultsLoaded) {
            if (!launchInstrumentsFromDraft) launchInstruments = joinArray(choice.optJSONArray("instruments"));
            if (!launchBenchmarksFromDraft) launchBenchmarks = joinArray(choice.optJSONArray("benchmarks"));
            launchInstrumentsFromDraft = false;
            launchBenchmarksFromDraft = false;
            launchDefaultsLoaded = true;
        }
        if (!draftExpectedVersion.isBlank() && !draftExpectedVersion.equals(choice.optString("strategy_version"))) {
            warningBanner(form, "策略版本已变化",
                    "来源报告版本为 " + draftExpectedVersion + "，当前本机版本为 " + choice.optString("strategy_version") + "，请核对参数。", AMBER);
        }
        if (!standaloneLaunch && groupDef.length() > 0 && !draftExpectedGroupRev.isBlank()
                && !draftExpectedGroupRev.equals(groupDef.optString("revision"))) {
            warningBanner(form, "组合定义已变化", "当前组合与来源报告时的定义版本不一致，请核对成员与参数。", AMBER);
        }
        String effectiveGroupId = groupId;
        JSONObject effectiveGroupDef = groupDef;

        JSONObject groupsMap = at(groupsData, "groups");
        entry(form, "运行目标", standaloneLaunch
                ? "单策略 [" + runtimeTag(choice) + "] · " + choice.optString("name", choice.optString("id")) + "  " + message(choice, "strategy_version", "")
                : (groupDef.length() > 0 ? "组合 [" + groupRuntimeTag(groupDef, choices) + "] · " + message(groupDef, "name", groupId) + " · " + groupId
                   : "[" + runtimeTag(choice) + "] " + choice.optString("name", choice.optString("id")) + "  " + message(choice, "strategy_version", "")), () -> {
            List<String> labels = new ArrayList<>();
            for (JSONObject c : choices) labels.add("单策略 [" + runtimeTag(c) + "] · " + c.optString("name", c.optString("id")) + "  " + message(c, "strategy_version", ""));
            List<String> gIds = collectGroupIds(groupsMap, "");
            for (String gid : gIds) {
                JSONObject gd = at(groupsMap, gid);
                labels.add("组合 [" + groupRuntimeTag(gd, choices) + "] · " + message(gd, "name", gid) + " · " + gid);
            }
            app.showDialog(new AlertDialog.Builder(app).setTitle("选择启动目标").setItems(labels.toArray(new String[0]), (d, idx) -> {
                if (idx < choices.size()) {
                    JSONObject picked = choices.get(idx);
                    standaloneLaunch = true;
                    draftExpectedVersion = "";
                    draftExpectedGroupRev = "";
                    launchInstrumentsFromDraft = false;
                    launchBenchmarksFromDraft = false;
                    pendingApplyGroupDraft = false;
                    launchStrategyId = picked.optString("id");
                    launchInstruments = joinArray(picked.optJSONArray("instruments"));
                    launchBenchmarks = joinArray(picked.optJSONArray("benchmarks"));
                    launchDefaultsLoaded = true;
                    launchParams.clear();
                    memberLaunchOverrides.clear();
                    reuseRegistration = false;
                    applySavedDraftIfMatching(picked, null);
                } else {
                    String gid = gIds.get(idx - choices.size());
                    JSONObject gd = at(groupsMap, gid);
                    standaloneLaunch = false;
                    selectedGroup = gid;
                    draftExpectedVersion = "";
                    draftExpectedGroupRev = "";
                    launchInstrumentsFromDraft = false;
                    launchBenchmarksFromDraft = false;
                    pendingApplyGroupDraft = true;
                    launchStrategyId = gd.optString("strategy", "");
                    launchDefaultsLoaded = false;
                    launchParams.clear();
                    memberLaunchOverrides.clear();
                    reuseRegistration = false;
                }
                parent.renderAgain();
            }));
        });

        JSONObject target = at(choice, "deployment_target");
        if (target.length() > 0) {
            String mode = ParityLogic.validExecutionMode(message(target, "execution_mode", ""));
            entry(form, "部署路由", executionModeLabel(mode), null);
            String env = message(target, "account_environment", "");
            if (!env.isBlank()) entry(form, "账户环境", "live".equals(env) ? "实盘" : "simulation".equals(env) ? "仿真" : env, null);
            String binding = message(target, "binding_id", "");
            if (!binding.isBlank()) entry(form, "绑定账户", binding, null);
        }

        String unavail = choice.isNull("unavailable") ? "" : choice.optString("unavailable", "");
        if (!unavail.isBlank()) warningBanner(form, "策略暂不可启动", unavail, AMBER);

        EditText instEdit = app.field(form, "交易标的（逗号分隔）", InputType.TYPE_CLASS_TEXT);
        instEdit.setText(launchInstruments);
        instEdit.setEnabled(!choice.optBoolean("fixed_instruments") && !reuseRegistration);

        EditText benchEdit = app.field(form, "业绩基准（可选，逗号分隔）", InputType.TYPE_CLASS_TEXT);
        benchEdit.setText(launchBenchmarks);
        benchEdit.setEnabled(!reuseRegistration);

        JSONObject paramDefs = at(choice, "parameters");
        Map<String, Object> editableControls = new LinkedHashMap<>();
        Map<String, Object> enumSelected = new LinkedHashMap<>();
        if (paramDefs.length() > 0) {
            section(form, "运行参数");
            for (String key : keys(paramDefs)) {
                JSONObject spec = at(paramDefs, key);
                String labelText = message(spec, "label", key);
                Object rawCur = launchParams.containsKey(key) ? launchParams.get(key) : spec.opt("default");
                Object cur = rawCur == JSONObject.NULL ? null : rawCur;
                JSONArray opts = spec.optJSONArray("options");
                if (!spec.optBoolean("editable", true) || reuseRegistration) {
                    entry(form, labelText, cur == null ? "—" : String.valueOf(cur), null);
                } else if (opts != null && opts.length() > 0) {
                    enumSelected.put(key, cur);
                    String[] optLabels = new String[opts.length()];
                    for (int i = 0; i < opts.length(); i++) optLabels[i] = String.valueOf(opts.opt(i));
                    entry(form, labelText, cur == null ? "—" : String.valueOf(cur), () ->
                            app.showDialog(new AlertDialog.Builder(app).setTitle(labelText)
                                    .setItems(optLabels, (d, idx) -> {
                                        launchParams.put(key, opts.opt(idx));
                                        launchInstruments = instEdit.getText().toString();
                                        launchBenchmarks = benchEdit.getText().toString();
                                        parent.renderAgain();
                                    })));
                } else if ("boolean".equals(spec.optString("type"))) {
                    CheckBox box = new CheckBox(app);
                    box.setText(labelText);
                    box.setChecked(Boolean.TRUE.equals(cur));
                    form.addView(box);
                    editableControls.put(key, box);
                } else {
                    EditText edit = app.field(form, labelText, "string".equals(spec.optString("type"))
                            ? InputType.TYPE_CLASS_TEXT
                            : InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_SIGNED | InputType.TYPE_NUMBER_FLAG_DECIMAL);
                    edit.setText(cur == null ? "" : String.valueOf(cur));
                    editableControls.put(key, edit);
                }
            }
        }

        if (!standaloneLaunch && effectiveGroupDef.length() > 0 && !memberLaunchOverrides.isEmpty() && !reuseRegistration) {
            entry(form, "成员参数覆盖", "已带入 " + memberLaunchOverrides.size() + " 项（点击清除）", () -> {
                memberLaunchOverrides.clear();
                parent.renderAgain();
            });
        }

        Runnable collectFormParams = () -> {
            launchInstruments = instEdit.getText().toString();
            launchBenchmarks = benchEdit.getText().toString();
            for (Map.Entry<String, Object> e : enumSelected.entrySet()) {
                launchParams.put(e.getKey(), e.getValue());
            }
            for (String key : keys(paramDefs)) {
                if (editableControls.containsKey(key)) {
                    Object ctrl = editableControls.get(key);
                    if (ctrl instanceof CheckBox cb) launchParams.put(key, cb.isChecked());
                    else launchParams.put(key, parseTypedParam(((EditText) ctrl).getText().toString().strip(), at(paramDefs, key)));
                }
            }
        };

        Button saveDraftBtn = button(app, "保存草稿", false, v -> {
            try {
                collectFormParams.run();
                JSONObject params = buildParamsJson(paramDefs);
                List<String> instList = splitCodes(launchInstruments);
                List<String> benchList = splitCodes(launchBenchmarks);
                JSONObject draftBody = NativeApi.object(
                        "strategy", choice.optString("id"),
                        "version", message(choice, "strategy_version", ""),
                        "parameters", params,
                        "benchmarks", new JSONArray(benchList));
                if (!instList.isEmpty()) draftBody.put("instruments", new JSONArray(instList));
                if (!standaloneLaunch && effectiveGroupDef.length() > 0 && !effectiveGroupId.isBlank()) {
                    draftBody.put("group_id", effectiveGroupId);
                    draftBody.put("group_revision", effectiveGroupDef.optString("revision", ""));
                    if (!memberLaunchOverrides.isEmpty()) draftBody.put("overrides", buildOverridesJson());
                }
                v.setEnabled(false);
                app.request(api -> api.write("PUT", DRAFTS, draftBody),
                        res -> {
                            v.setEnabled(true);
                            Toast.makeText(app, "已保存策略草稿", Toast.LENGTH_SHORT).show();
                        },
                        err -> {
                            v.setEnabled(true);
                            show(app, "保存草稿失败", NativeActivity.error(err));
                        });
            } catch (Exception err) {
                show(app, "参数校验失败", NativeActivity.error(err));
            }
        });

        Button previewBtn = button(app, "预览启动", true, v -> {
            if (!unavail.isBlank()) { show(app, "无法启动", unavail); return; }
            try {
                collectFormParams.run();
                JSONObject params = buildParamsJson(paramDefs);
                List<String> instList = splitCodes(launchInstruments);
                List<String> benchList = splitCodes(launchBenchmarks);
                boolean useServerPreview = controlData.optBoolean("preview_supported", true) && !reuseRegistration;
                if (useServerPreview) {
                    JSONObject reqBody = NativeApi.object(
                            "strategy", choice.optString("id"),
                            "version", message(choice, "strategy_version", ""),
                            "instruments", instList.isEmpty() ? JSONObject.NULL : new JSONArray(instList),
                            "benchmarks", new JSONArray(benchList),
                            "parameters", params,
                            "tab_id", tabId,
                            "action", "start");
                    if (instList.isEmpty()) reqBody.remove("instruments");
                    if (!standaloneLaunch && !effectiveGroupId.isBlank()) {
                        reqBody.put("group_id", effectiveGroupId);
                        if (effectiveGroupDef.length() > 0 && !memberLaunchOverrides.isEmpty()) {
                            reqBody.put("overrides", buildOverridesJson());
                        }
                    }
                    v.setEnabled(false);
                    app.request(api -> {
                        String diffNote = "";
                        try {
                            JSONObject resolveBody = NativeApi.object(
                                    "strategy", choice.optString("id"),
                                    "version", message(choice, "strategy_version", ""),
                                    "benchmarks", new JSONArray(benchList),
                                    "parameters", params);
                            if (!instList.isEmpty()) resolveBody.put("instruments", new JSONArray(instList));
                            if (!standaloneLaunch && effectiveGroupDef.length() > 0 && !effectiveGroupId.isBlank()) {
                                resolveBody.put("group_id", effectiveGroupId);
                                resolveBody.put("group_revision", effectiveGroupDef.optString("revision", ""));
                                if (!memberLaunchOverrides.isEmpty()) {
                                    resolveBody.put("overrides", buildOverridesJson());
                                }
                            }
                            JSONObject resolved = api.write("POST", RESOLVE + "?mode=online", resolveBody);
                            JSONArray diffs = resolved.optJSONArray("differences");
                            if (diffs != null && diffs.length() > 0) diffNote = "模式差异：" + joinArray(diffs);
                        } catch (NativeApi.ResponseError ignored) { }
                        JSONObject prev = api.write("POST", PREVIEW, reqBody);
                        return new Object[]{prev, diffNote};
                    }, resBundle -> {
                        v.setEnabled(true);
                        serverPreview = (JSONObject) resBundle[0];
                        serverPreviewDiffNote = (String) resBundle[1];
                        serverPreviewBody = reqBody;
                        serverPreviewOpId = UUID.randomUUID().toString().replace("-", "");
                        takeoverInputs.clear();
                        liveConfirmed = false;
                        parent.renderAgain();
                    }, err -> {
                        v.setEnabled(true);
                        show(app, "启动预览失败", NativeActivity.error(err));
                    });
                    return;
                }
                Map<String, String> diffs = new LinkedHashMap<>();
                JSONObject prevParams = reuseRegistration ? at(at(currentRun, "settings"), "parameters")
                        : (choice.optString("id").equals(currentRun.optString("strategy_id")) ? at(at(currentRun, "settings"), "parameters") : new JSONObject());
                for (String key : keys(paramDefs)) {
                    JSONObject spec = at(paramDefs, key);
                    Object value = launchParams.containsKey(key) ? launchParams.get(key) : spec.opt("default");
                    Object base = prevParams.has(key) ? prevParams.opt(key) : spec.opt("default");
                    if (!String.valueOf(base).equals(String.valueOf(value))) {
                        diffs.put(message(spec, "label", key), String.valueOf(base) + " → " + value);
                    }
                }
                startDraft = new StartDraft(effectiveGroupId, choice.optString("id"), message(choice, "strategy_version", ""),
                        runtimeTag(choice), message(choice, "entry", ""), message(choice, "entrypoint", ""),
                        instList, benchList, params, target,
                        effectiveGroupDef.optString("revision", ""), diffs, reuseRegistration);
                liveConfirmed = false;
                parent.renderAgain();
            } catch (Exception err) {
                show(app, "参数校验失败", NativeActivity.error(err));
            }
        });
        saveDraftBtn.setEnabled(!reuseRegistration && unavail.isBlank());
        previewBtn.setEnabled((standaloneLaunch || !hasPending) && unavail.isBlank());
        buttonRow(form, saveDraftBtn, previewBtn);
    }

    private JSONObject buildParamsJson(JSONObject paramDefs) throws JSONException {
        JSONObject params = new JSONObject();
        for (String key : keys(paramDefs)) {
            JSONObject spec = at(paramDefs, key);
            Object val = launchParams.containsKey(key) ? launchParams.get(key) : spec.opt("default");
            params.put(key, val == null ? JSONObject.NULL : val);
        }
        return params;
    }

    private void applySavedDraftIfMatching(JSONObject choice, JSONObject groupDef) {
        if (draftsData == null || choice == null) return;
        String key = (groupDef != null && !selectedGroup.isBlank()) ? "group:" + selectedGroup : "strategy:" + choice.optString("id");
        JSONObject d = draftsData.optJSONObject(key);
        if (d == null) return;
        if (!choice.optString("strategy_version").equals(d.optString("version"))) return;
        if (groupDef != null && !groupDef.optString("revision").equals(d.optString("group_revision"))) return;
        if (d.has("instruments")) launchInstruments = joinArray(d.optJSONArray("instruments"));
        if (d.has("benchmarks")) launchBenchmarks = joinArray(d.optJSONArray("benchmarks"));
        JSONObject dp = d.optJSONObject("parameters");
        if (dp != null) for (String k : keys(dp)) launchParams.put(k, dp.opt(k));
        loadOverridesFromJson(d.optJSONObject("overrides"));
    }

    private void renderServerPreview(LinearLayout body) {
        JSONObject result = serverPreview;
        String previewGroupId = result.optString("group_id", selectedGroup);
        String execMode = ParityLogic.validExecutionMode(message(result, "execution_mode", ""));
        boolean isLive = "qmt_counter".equals(execMode);
        boolean autoCreate = result.optBoolean("auto_create");
        boolean reuseAuto = result.optBoolean("reuse_auto");
        String heading = autoCreate ? "确认时自动建组 · " + previewGroupId
                : reuseAuto ? "复用自动组 · " + previewGroupId
                : "使用已登记组合 · " + previewGroupId;
        warningBanner(body, isLive ? "实盘/柜台启动风险提示 · " + heading : heading,
                isLive ? "当前路由为柜台执行（qmt_counter），确认后可能向真实或仿真柜台发出委托。"
                        : "请核对以下服务端预检结果后再确认启动。", isLive ? RED : ACCENT);
        if (!serverPreviewDiffNote.isBlank()) body.addView(app.hint(serverPreviewDiffNote));

        LinearLayout info = panel(body);
        JSONObject eff = at(result, "effective");
        String effStrategyId = message(eff, "strategy", launchStrategyId);
        JSONObject previewChoice = findChoice(rows(controlData, "strategies"), effStrategyId);
        String previewRuntime = previewChoice != null ? runtimeTag(previewChoice)
                : ("wtgo".equals(message(eff, "runtime", "")) || "wtgo".equals(message(result, "runtime", "")) ? "wtgo" : "wtpy");
        entry(info, "策略", "[" + previewRuntime + "] " + effStrategyId + " @ " + result.optString("strategy_version", ""), null);
        entry(info, "执行路由", executionModeLabel(execMode), null);
        entry(info, "脱敏账户", message(result, "binding_id", "未绑定账户"), null);
        String env = message(result, "account_environment", "");
        entry(info, "账户环境", "live".equals(env) ? "实盘（配置标记，券商环境未核实）"
                : "simulation".equals(env) ? "本地仿真（配置标记）" : "账户环境待核验", null);
        entry(info, "交易路由", message(result, "trade_route", "observe_only"), null);
        JSONObject conds = at(result, "conditions");
        entry(info, "执行权限", (conds.optBoolean("writable") ? "允许写入" : "只读") + " · "
                + (conds.optBoolean("allocation") ? "启用分账" : "无分账"), null);
        if (!result.isNull("expires_at")) {
            long expSec = result.optLong("expires_at", 0);
            if (expSec > 0) entry(info, "确认截止", new java.text.SimpleDateFormat("HH:mm:ss", Locale.CHINA).format(new java.util.Date(expSec * 1000L)), null);
        }
        JSONArray liveGroups = result.optJSONArray("live_groups");
        entry(info, "同策略在线组", liveGroups == null || liveGroups.length() == 0 ? "无" : joinArray(liveGroups), null);

        // Existing groups quick switch
        List<JSONObject> existingGroups = rows(result, "existing_groups");
        if (!existingGroups.isEmpty()) {
            section(body, "改用已有组合");
            LinearLayout swCard = panel(body);
            for (JSONObject eg : existingGroups) {
                String egId = eg.optString("group_id", "");
                entry(swCard, "改用 " + eg.optString("name", egId), egId, () -> {
                    standaloneLaunch = false;
                    selectedGroup = egId;
                    serverPreview = null;
                    serverPreviewBody = null;
                    serverPreviewOpId = "";
                    takeoverInputs.clear();
                    parent.renderAgain();
                });
            }
        }

        // Allocation preview & takeover inventory inputs
        JSONObject alloc = result.optJSONObject("allocation_preview");
        boolean allocError = false;
        Map<String, EditText> invEdits = new LinkedHashMap<>();
        if (alloc != null && alloc.length() > 0) {
            section(body, "分账资金与持仓接管");
            LinearLayout aCard = panel(body);
            String aStatus = alloc.optString("status", "");
            if ("error".equals(aStatus)) {
                allocError = true;
                warningBanner(aCard, "分账预览失败", message(alloc, "error", "请重新预览"), RED);
            }
            if (!alloc.isNull("available_cash")) {
                entry(aCard, "账户可用资金", money(alloc.optDouble("available_cash")) + " 元", null);
            }
            double shortfall = alloc.optDouble("cash_shortfall", 0);
            if (!alloc.has("cash_shortfall") && !alloc.isNull("required_cash") && !alloc.isNull("available_cash")) {
                shortfall = alloc.optDouble("required_cash") - alloc.optDouble("available_cash");
            }
            if (Double.isFinite(shortfall) && shortfall > 0.001) {
                warningBanner(aCard, "可用资金不足", "分账本金缺口 " + money(shortfall) + " 元。", RED);
            }
            if ("existing".equals(aStatus)) aCard.addView(app.hint("沿用已有分账持仓"));
            List<JSONObject> holdings = rows(alloc, "holdings");
            for (JSONObject h : holdings) {
                String sym = h.optString("symbol", "");
                long qty = h.optLong("quantity", 0);
                long sellable = h.optLong("sellable", 0);
                aCard.addView(caption(app, sym + " 持仓 " + qty + " 股 · 可卖 " + sellable + " 股"));
                for (JSONObject part : rows(h, "parts")) {
                    String member = part.optString("member", "");
                    String shortMem = member.contains("/") ? member.substring(member.lastIndexOf('/') + 1) : member;
                    String key = member + ":" + sym;
                    EditText ed = app.field(aCard, shortMem + " 接管股数（0–" + qty + "）", InputType.TYPE_CLASS_NUMBER);
                    ed.setText(takeoverInputs.getOrDefault(key, "0"));
                    invEdits.put(key, ed);
                }
            }
        }

        Button confirmBtn = button(app, "确认启动在线", true, v -> submitServerPreviewStart(result, alloc, invEdits));
        boolean needsAck = isLive || (!"read_only".equals(execMode) && !"local_paper".equals(execMode));
        if (needsAck) {
            CheckBox ack = new CheckBox(app);
            ack.setText(isLive
                    ? "我已核对实盘/柜台账户、标的与参数，确认启动"
                    : "执行路由未明确（" + executionModeLabel(execMode) + "），我已核对目标环境与参数");
            ack.setChecked(liveConfirmed);
            confirmBtn.setEnabled(liveConfirmed && !allocError);
            ack.setOnCheckedChangeListener((btn, checked) -> {
                liveConfirmed = checked;
                confirmBtn.setEnabled(checked && !"error".equals(alloc == null ? "" : alloc.optString("status")));
            });
            body.addView(ack);
        } else {
            confirmBtn.setEnabled(!allocError);
        }
        buttonRow(body, button(app, "返回修改", false, v -> {
            serverPreview = null;
            serverPreviewBody = null;
            serverPreviewOpId = "";
            takeoverInputs.clear();
            liveConfirmed = false;
            parent.renderAgain();
        }), confirmBtn);
    }

    private void submitServerPreviewStart(JSONObject result, JSONObject alloc, Map<String, EditText> invEdits) {
        if (sendingOpId != null) return;
        String targetGroup = result.optString("group_id", selectedGroup);
        PendingOp existing = readPending(targetGroup);
        if (existing != null) {
            serverPreview = null;
            show(app, "已有待核对操作", "检测到该策略组存在未核实操作，已切换为先核对原操作编号。");
            pollOperation(existing);
            parent.renderAgain();
            return;
        }
        try {
            JSONObject payload = copyJson(serverPreviewBody);
            String opId = serverPreviewOpId.isBlank() ? UUID.randomUUID().toString().replace("-", "") : serverPreviewOpId;
            payload.put("operation_id", opId);
            payload.put("action", "start");
            payload.put("tab_id", tabId);
            payload.put("preview_digest", result.optString("preview_digest", ""));
            String execMode = ParityLogic.validExecutionMode(message(result, "execution_mode", ""));
            String depDigest = message(result, "deployment_digest", "");
            if (!execMode.isEmpty()) payload.put("expected_execution_mode", execMode);
            if (ParityLogic.isValidHex(depDigest, 64)) payload.put("expected_deployment_digest", depDigest);

            if (alloc != null && alloc.length() > 0) {
                if ("error".equals(alloc.optString("status"))) {
                    show(app, "无法启动", message(alloc, "error", "分账预览失败，请重新预览"));
                    return;
                }
                JSONObject quantities = new JSONObject();
                boolean hasAny = false;
                for (JSONObject h : rows(alloc, "holdings")) {
                    String sym = h.optString("symbol", "");
                    long maxQty = h.optLong("quantity", 0);
                    long total = 0;
                    for (JSONObject part : rows(h, "parts")) {
                        String member = part.optString("member", "");
                        String key = member + ":" + sym;
                        EditText ed = invEdits.get(key);
                        String raw = ed == null ? "0" : ed.getText().toString().strip();
                        takeoverInputs.put(key, raw);
                        long q = raw.isEmpty() ? 0 : Long.parseLong(raw);
                        if (q < 0) throw new IllegalArgumentException(sym + " 接管股数不能为负");
                        total += q;
                        if (q > 0) {
                            JSONObject mq = quantities.optJSONObject(member);
                            if (mq == null) { mq = new JSONObject(); quantities.put(member, mq); }
                            mq.put(sym, q);
                            hasAny = true;
                        }
                    }
                    if (total > maxQty) throw new IllegalArgumentException(sym + " 接管合计超过账户持仓 " + maxQty);
                }
                if (alloc.optBoolean("requires_inventory") || hasAny) {
                    String baseline = alloc.optString("inventory_baseline", "");
                    if (baseline.isBlank()) throw new IllegalArgumentException("持仓基线缺失，请重新预览");
                    payload.put("inventory_baseline", baseline);
                    payload.put("inventory_quantities", quantities);
                }
            }

            PendingOp op = new PendingOp(opId, targetGroup, "start", "", "启动 " + payload.optString("strategy", ""), false, "");
            if (!persistPending(op)) {
                show(app, "无法发送", "未能保存操作编号，请重试。");
                return;
            }
            sendingOpId = opId;
            lastOpState = null;
            pollStoppedOnError = false;
            lastOpMessage = "正在提交启动请求…";
            selectedGroup = targetGroup;
            standaloneLaunch = false;
            serverPreview = null;
            serverPreviewBody = null;
            serverPreviewOpId = "";
            takeoverInputs.clear();
            liveConfirmed = false;
            dispatchOperation(op, payload);
            parent.renderAgain();
        } catch (Exception err) {
            show(app, "无法提交", NativeActivity.error(err));
        }
    }

    private void renderStartPreview(LinearLayout body) {
        StartDraft draft = startDraft;
        JSONObject target = draft.target();
        String execMode = ParityLogic.validExecutionMode(message(target, "execution_mode", ""));
        boolean isLive = "qmt_counter".equals(execMode);
        if (isLive) {
            warningBanner(body, "实盘/柜台启动风险提示",
                    "当前路由为柜台执行（qmt_counter），核对后可能向真实或仿真柜台发出委托。如已启用采集服务，收盘后次交易日将自动重新核验启动，手动停止可取消自动恢复。",
                    RED);
        } else {
            warningBanner(body, "启动预览", "请核对以下策略组、路由、参数与账户信息后再确认启动。", ACCENT);
        }
        LinearLayout info = panel(body);
        entry(info, "策略组", draft.groupId(), null);
        entry(info, "策略", "[" + draft.runtime() + "] " + draft.strategyId(), null);
        entry(info, "策略版本", draft.version().isBlank() ? "—" : draft.version(), null);
        if ("wtgo".equals(draft.runtime()) && !draft.entrypoint().isBlank()) {
            entry(info, "注册入口", draft.entrypoint(), null);
        } else if (!draft.entry().isBlank()) {
            entry(info, "入口", draft.entry(), null);
        }
        entry(info, "交易标的", draft.instruments().isEmpty() ? "默认" : String.join(", ", draft.instruments()), null);
        entry(info, "业绩基准", draft.benchmarks().isEmpty() ? "未设置" : String.join(", ", draft.benchmarks()), null);
        entry(info, "执行路由", executionModeLabel(execMode), null);
        if (target.length() > 0) {
            entry(info, "账户环境", message(target, "account_environment", "—"), null);
            entry(info, "脱敏账户", message(target, "binding_id", "—"), null);
            String digest = message(target, "deployment_digest", "");
            if (digest.length() >= 12) entry(info, "部署摘要", digest.substring(0, 12) + "…", null);
        }
        if (!draft.diffs().isEmpty()) {
            section(body, "参数变化");
            LinearLayout diffCard = panel(body);
            for (Map.Entry<String, String> item : draft.diffs().entrySet()) {
                entry(diffCard, item.getKey(), item.getValue(), null);
            }
        }
        Button confirmBtn = button(app, "确认启动策略组", true, v -> submitStart(draft));
        boolean needsAck = isLive || (!"read_only".equals(execMode) && !"local_paper".equals(execMode));
        if (needsAck) {
            CheckBox ack = new CheckBox(app);
            ack.setText(isLive
                    ? "我已核对实盘/柜台账户、标的与参数，确认启动"
                    : "执行路由未明确（" + executionModeLabel(execMode) + "），我已核对目标环境与参数");
            ack.setChecked(liveConfirmed);
            confirmBtn.setEnabled(liveConfirmed);
            ack.setOnCheckedChangeListener((btn, checked) -> {
                liveConfirmed = checked;
                confirmBtn.setEnabled(checked);
            });
            body.addView(ack);
        }
        buttonRow(body, button(app, "返回修改", false, v -> {
            startDraft = null;
            liveConfirmed = false;
            parent.renderAgain();
        }), confirmBtn);
    }

    private void submitStart(StartDraft draft) {
        if (sendingOpId != null) return;
        PendingOp existing = readPending(draft.groupId());
        if (existing != null) {
            startDraft = null;
            show(app, "已有待核对操作", "检测到该策略组存在未核实操作，已切换为先核对原操作编号。");
            pollOperation(existing);
            parent.renderAgain();
            return;
        }
        try {
            String opId = UUID.randomUUID().toString().replace("-", "");
            JSONObject payload = NativeApi.object("group_id", draft.groupId(), "action", "start",
                    "operation_id", opId);
            if (!draft.reuseRegistration()) {
                payload.put("strategy", draft.strategyId());
                if (!draft.version().isBlank()) payload.put("version", draft.version());
                if (!draft.instruments().isEmpty()) payload.put("instruments", new JSONArray(draft.instruments()));
                payload.put("benchmarks", new JSONArray(draft.benchmarks()));
                if (draft.parameters().length() > 0) payload.put("parameters", draft.parameters());
            }
            String mode = ParityLogic.validExecutionMode(message(draft.target(), "execution_mode", ""));
            String digest = message(draft.target(), "deployment_digest", "");
            if (!mode.isEmpty()) payload.put("expected_execution_mode", mode);
            if (ParityLogic.isValidHex(digest, 64)) payload.put("expected_deployment_digest", digest);

            PendingOp op = new PendingOp(opId, draft.groupId(), "start", "", "启动 " + draft.strategyId(), false, "");
            if (!persistPending(op)) {
                show(app, "无法发送", "未能保存操作编号，请重试。");
                return;
            }
            sendingOpId = opId;
            lastOpState = null;
            pollStoppedOnError = false;
            lastOpMessage = "正在提交启动请求…";
            startDraft = null;
            liveConfirmed = false;
            dispatchOperation(op, payload);
            parent.renderAgain();
        } catch (JSONException err) {
            show(app, "参数无效", NativeActivity.error(err));
        }
    }

    private void confirmStop(String groupId, String runId) {
        app.showDialog(new AlertDialog.Builder(app).setTitle("确认停止策略组")
                .setMessage("策略组：" + groupId + "\n运行编号：" + runId + "\n停止前建议核对在挂委托。")
                .setNeutralButton("查看在挂委托", (d, w) -> app.openAccountOrders("working", runId))
                .setNegativeButton("取消", null)
                .setPositiveButton("确认停止", (d, w) -> submitStop(groupId, runId, null)));
    }

    private void submitStop(String groupId, String runId, String forceAfter) {
        if (sendingOpId != null) return;
        if (forceAfter == null || forceAfter.isBlank()) {
            PendingOp existing = readPending(groupId);
            if (existing != null) {
                show(app, "已有待核对操作", "检测到该策略组存在未核实操作，已切换为先核对原操作编号。");
                pollOperation(existing);
                parent.renderAgain();
                return;
            }
        }
        try {
            String opId = UUID.randomUUID().toString().replace("-", "");
            JSONObject payload = NativeApi.object("group_id", groupId, "action", "stop",
                    "operation_id", opId, "run_id", runId);
            String fallbackOpId = (forceAfter != null && !forceAfter.isBlank()) ? normalizeOpId(forceAfter) : "";
            if (!fallbackOpId.isEmpty()) payload.put("force_after", fallbackOpId);
            PendingOp op = new PendingOp(opId, groupId, "stop", runId,
                    fallbackOpId.isEmpty() ? "停止运行 " + runId : "强制结束 " + runId, false, fallbackOpId);
            if (!persistPending(op)) {
                show(app, "无法发送", "未能保存操作编号，请重试。");
                return;
            }
            sendingOpId = opId;
            lastOpState = null;
            pollStoppedOnError = false;
            lastOpMessage = forceAfter == null ? "正在提交停止请求…" : "正在提交强制结束请求…";
            dispatchOperation(op, payload);
            parent.renderAgain();
        } catch (JSONException err) {
            show(app, "参数无效", NativeActivity.error(err));
        }
    }

    private void dispatchOperation(PendingOp op, JSONObject payload) {
        app.requestForSession(api -> api.write("POST", CONTROL, payload), response -> {
            if (normalizeOpId(op.operationId()).equals(normalizeOpId(sendingOpId))) sendingOpId = null;
            handleOperationResponse(op, response);
        }, failure -> {
            if (normalizeOpId(op.operationId()).equals(normalizeOpId(sendingOpId))) sendingOpId = null;
            if (failure instanceof NativeApi.ResponseError rejected && isDeterministicRejection(rejected)) {
                clearOrRestorePending(op);
                lastOpMessage = "操作被拒绝：" + rejected.getMessage();
                Toast.makeText(app, lastOpMessage, Toast.LENGTH_LONG).show();
            } else {
                lastOpMessage = "请求未确认（" + NativeActivity.error(failure) + "），已保留操作编号待核对";
            }
            parent.renderAgain();
        });
    }

    private void renderPendingOpCard(LinearLayout body, PendingOp op) {
        boolean stateMatches = lastOpState != null
                && normalizeOpId(op.operationId()).equals(normalizeOpId(lastOpState.optString("operation_id")));
        boolean timedOut = op.stopTimeout() || (stateMatches && lastOpState.optBoolean("stop_timeout"));
        String state = stateMatches ? lastOpState.optString("state", "") : "";
        String detail = "操作编号：" + op.operationId() + "\n" + op.summary()
                + (state.isBlank() ? "" : "\n状态：" + opStateLabel(state))
                + (lastOpMessage.isBlank() ? "" : "\n" + lastOpMessage);
        LinearLayout box = warningBanner(body, timedOut ? "停止超时 · 等待策略清理" : "存在待核对操作", detail, timedOut ? RED : AMBER);
        Button checkBtn = button(app, "核对原操作", false, v -> {
            pollStoppedOnError = false;
            pollOperation(op);
        });
        checkBtn.setEnabled(sendingOpId == null);
        if (timedOut && "stop".equals(op.action()) && !op.runId().isBlank()) {
            Button forceBtn = button(app, "强制结束进程", true, v -> app.showDialog(new AlertDialog.Builder(app)
                    .setTitle("强制结束策略进程？")
                    .setMessage("强制结束可能中断成交持久化或对账，请先核实进程及在挂委托。\n原停止操作：" + op.operationId())
                    .setNegativeButton("取消", null)
                    .setPositiveButton("确认强制结束", (d, w) -> submitStop(op.groupId(), op.runId(), op.operationId()))));
            forceBtn.setEnabled(sendingOpId == null);
            buttonRow(box, checkBtn, forceBtn);
        } else {
            Button dismissBtn = button(app, "忽略本地记录", false, v -> {
                clearOrRestorePending(op);
                lastOpState = null;
                lastOpMessage = "";
                parent.renderAgain();
            });
            dismissBtn.setEnabled(!normalizeOpId(op.operationId()).equals(normalizeOpId(sendingOpId)));
            buttonRow(box, checkBtn, dismissBtn);
        }
        if (!pollStoppedOnError && sendingOpId == null
                && ("accepted".equals(state) || "running".equals(state) || state.isBlank())) {
            long gen = app.currentGeneration();
            app.scheduleForScreen(gen, 1500L, () -> pollOperation(op));
        }
    }

    private void pollOperation(PendingOp op) {
        app.requestForSession(api -> api.get(OPS + Uri.encode(op.operationId())),
                response -> {
                    pollStoppedOnError = false;
                    handleOperationResponse(op, response);
                },
                failure -> {
                    if (failure instanceof NativeApi.ResponseError missing && missing.status == 404) {
                        pollStoppedOnError = true;
                        if (!normalizeOpId(op.operationId()).equals(normalizeOpId(sendingOpId))) {
                            clearOrRestorePending(op);
                            lastOpMessage = "服务端未查到原操作编号";
                        }
                    } else {
                        pollStoppedOnError = true;
                        lastOpMessage = NativeActivity.error(failure) + "（已暂停自动轮询，可点击核对原操作重试）";
                    }
                    app.refreshStrategy();
                });
    }

    private void handleOperationResponse(PendingOp op, JSONObject response) {
        String respGroup = message(response, "group_id", "");
        if (!respGroup.isEmpty() && !op.groupId().equals(respGroup)) {
            pollStoppedOnError = true;
            lastOpMessage = "返回的操作所属策略组与当前不一致，请刷新核对";
            app.refreshStrategy();
            return;
        }
        lastOpState = response;
        String state = response.optString("state", "unknown");
        String msg = response.isNull("message") ? "" : response.optString("message", "");
        boolean stopTimeout = response.optBoolean("stop_timeout");
        lastOpMessage = msg;
        if ("succeeded".equals(state)) {
            clearPending(op.groupId(), op.operationId());
            Toast.makeText(app, opStateLabel(state) + (msg.isBlank() ? "" : "：" + msg), Toast.LENGTH_LONG).show();
        } else if ("failed".equals(state)) {
            clearOrRestorePending(op);
            Toast.makeText(app, opStateLabel(state) + (msg.isBlank() ? "" : "：" + msg), Toast.LENGTH_LONG).show();
        } else if ("unknown".equals(state) && stopTimeout) {
            persistPending(new PendingOp(op.operationId(), op.groupId(), op.action(), op.runId(), op.summary(), true,
                    op.fallbackTimeoutOpId() == null ? "" : op.fallbackTimeoutOpId()));
        }
        app.refreshStrategy();
    }

    private void startCreateGroup(List<String> freeSlots) {
        if (freeSlots.isEmpty()) return;
        creatingGroup = true;
        editingGroup = true;
        editSlot = freeSlots.get(0);
        editRevision = "";
        editName = "";
        List<JSONObject> choices = rows(controlData, "strategies");
        editStrategyId = choices.isEmpty() ? "" : choices.get(0).optString("id");
        editWeekdays = "0111110";
        editStart = "";
        editStop = "";
        editGuard = false;
        editMembers.clear();
        parent.renderAgain();
    }

    private void startEditGroup(String groupId, JSONObject def) {
        creatingGroup = false;
        editingGroup = true;
        editSlot = groupId;
        editRevision = def.optString("revision", "");
        editName = def.optString("name", groupId);
        editStrategyId = def.optString("strategy", "");
        editWeekdays = def.optString("weekdays", "0111110");
        editStart = def.isNull("start") ? "" : def.optString("start", "");
        editStop = def.isNull("stop") ? "" : def.optString("stop", "");
        editGuard = def.optBoolean("guard");
        editMembers.clear();
        for (JSONObject m : rows(def, "members")) {
            JSONObject copy = copyJson(m);
            copy.remove("version");
            editMembers.add(copy);
        }
        parent.renderAgain();
    }

    private void renderGroupEditor(LinearLayout body) {
        List<JSONObject> choices = rows(controlData, "strategies");
        List<String> freeSlots = collectFreeSlots(groupsData);
        LinearLayout form = panel(body);
        EditText nameEdit = app.field(form, "组合名称", InputType.TYPE_CLASS_TEXT);
        nameEdit.setText(editName);
        JSONObject activeChoice = findChoice(choices, editStrategyId);
        // Schedule & Guard widgets declared early so snapshotEditor() captures unsaved edits before any re-render.
        CheckBox[] dayBoxes = new CheckBox[7];
        for (int i = 0; i < 7; i++) {
            CheckBox cb = new CheckBox(app);
            cb.setText(WEEKDAY_LABELS[i]);
            cb.setTextSize(11);
            cb.setChecked(i < editWeekdays.length() && editWeekdays.charAt(i) == '1');
            dayBoxes[i] = cb;
        }
        EditText startEdit = new EditText(app);
        EditText stopEdit = new EditText(app);
        CheckBox guardBox = new CheckBox(app);
        Runnable snapshotEditor = () -> {
            editName = nameEdit.getText().toString().strip();
            editStart = startEdit.getText().toString().strip();
            editStop = stopEdit.getText().toString().strip();
            StringBuilder wd = new StringBuilder();
            for (CheckBox cb : dayBoxes) wd.append(cb.isChecked() ? '1' : '0');
            editWeekdays = wd.toString();
            editGuard = guardBox.isChecked();
        };

        if (creatingGroup && freeSlots.size() > 1) {
            entry(form, "组合槽位", editSlot, () -> {
                snapshotEditor.run();
                String[] slots = freeSlots.toArray(new String[0]);
                app.showDialog(new AlertDialog.Builder(app).setTitle("选择槽位").setItems(slots, (d, i) -> {
                    editSlot = slots[i];
                    parent.renderAgain();
                }));
            });
        } else {
            entry(form, "组合槽位", editSlot, null);
        }
        entry(form, "模板策略", activeChoice == null ? editStrategyId : "[" + runtimeTag(activeChoice) + "] " + activeChoice.optString("name", editStrategyId), () -> {
            snapshotEditor.run();
            String[] labels = choices.stream().map(c -> "[" + runtimeTag(c) + "] " + c.optString("name", c.optString("id"))).toArray(String[]::new);
            app.showDialog(new AlertDialog.Builder(app).setTitle("选择模板策略").setItems(labels, (d, i) -> {
                String nextStrat = choices.get(i).optString("id");
                if (!nextStrat.equals(editStrategyId)) {
                    editStrategyId = nextStrat;
                    editMembers.clear();
                }
                parent.renderAgain();
            }));
        });

        // Members editor (for CTA templates with eligible member choices)
        List<JSONObject> addableChoices = activeChoice != null && isCta(activeChoice)
                ? eligibleMemberChoices(-1, activeChoice, choices)
                : java.util.Collections.emptyList();
        boolean canAddMember = activeChoice != null && isCta(activeChoice) && !addableChoices.isEmpty();
        if (canAddMember || !editMembers.isEmpty()) {
            section(body, "附加成员（最多 15 个）");
            LinearLayout memCard = panel(body);
            for (int i = 0; i < editMembers.size(); i++) {
                int idx = i;
                JSONObject m = editMembers.get(i);
                String memStratId = message(m, "strategy", editStrategyId);
                if (memStratId.isBlank()) memStratId = editStrategyId;
                JSONObject memChoice = findChoice(choices, memStratId);
                String memRuntime = memChoice != null ? runtimeTag(memChoice)
                        : (!message(m, "runtime", "").isBlank() ? runtimeTag(m) : runtimeTag(activeChoice));
                String memInst = joinArray(m.optJSONArray("instruments"));
                String memDetail = (memStratId.isBlank() ? "" : memStratId)
                        + (!memStratId.isBlank() && !memInst.isBlank() ? " · " : "") + memInst;
                entry(memCard, m.optString("name") + " [" + memRuntime + "]", memDetail, () -> {
                    snapshotEditor.run();
                    openMemberEditor(idx, activeChoice, choices);
                });
            }
            if (editMembers.size() < 15 && canAddMember) {
                buttonRow(memCard, button(app, "＋ 添加成员", false, v -> {
                    snapshotEditor.run();
                    openMemberEditor(-1, activeChoice, choices);
                }));
            }
        }

        // Schedule & Guard
        section(body, "定时启停（北京时间）与异常守护");
        LinearLayout schedCard = panel(body);
        LinearLayout daysRow = row(app);
        for (int i = 0; i < 7; i++) daysRow.addView(dayBoxes[i], new LinearLayout.LayoutParams(0, -2, 1));
        schedCard.addView(daysRow);
        schedCard.addView(app.hint("启动时间（HH:MM，可留空）"));
        startEdit.setContentDescription("启动时间");
        startEdit.setInputType(InputType.TYPE_CLASS_TEXT);
        startEdit.setSingleLine();
        startEdit.setTextColor(INK);
        startEdit.setMinHeight(dp(app, 48));
        startEdit.setText(editStart);
        schedCard.addView(startEdit, -1, -2);
        schedCard.addView(app.hint("停止时间（HH:MM，可留空）"));
        stopEdit.setContentDescription("停止时间");
        stopEdit.setInputType(InputType.TYPE_CLASS_TEXT);
        stopEdit.setSingleLine();
        stopEdit.setTextColor(INK);
        stopEdit.setMinHeight(dp(app, 48));
        stopEdit.setText(editStop);
        schedCard.addView(stopEdit, -1, -2);
        guardBox.setText("异常退出后自动重启一次（仅限模拟/只读）");
        guardBox.setChecked(editGuard);
        schedCard.addView(guardBox);

        buttonRow(body,
                button(app, "取消", false, v -> { editingGroup = false; parent.renderAgain(); }),
                button(app, "保存组合", true, v -> {
                    String name = nameEdit.getText().toString().strip();
                    String sTime = startEdit.getText().toString().strip();
                    String eTime = stopEdit.getText().toString().strip();
                    StringBuilder wd = new StringBuilder();
                    for (CheckBox cb : dayBoxes) wd.append(cb.isChecked() ? '1' : '0');
                    if (!ParityLogic.isValidGroupName(name)) { nameEdit.setError("名称需为 1-48 位字母/数字/下划线/中文/点/+-"); return; }
                    if (!ParityLogic.isValidSchedule(wd.toString(), sTime, eTime)) {
                        show(app, "定时无效", "请至少选择一天；时间格式 HH:MM 且启动须早于停止。");
                        return;
                    }
                    try {
                        JSONArray members = new JSONArray();
                        for (JSONObject m : editMembers) {
                            JSONObject copy = copyJson(m);
                            copy.remove("version");
                            members.put(copy);
                        }
                        JSONObject payload = new JSONObject();
                        payload.put("name", name);
                        payload.put("strategy", editStrategyId);
                        payload.put("members", members);
                        payload.put("weekdays", wd.toString());
                        payload.put("start", sTime.isEmpty() ? JSONObject.NULL : sTime);
                        payload.put("stop", eTime.isEmpty() ? JSONObject.NULL : eTime);
                        payload.put("guard", guardBox.isChecked());
                        payload.put("revision", editRevision);
                        v.setEnabled(false);
                        app.request(api -> api.write("PUT", GROUPS + "/" + Uri.encode(editSlot), payload),
                                res -> {
                                    Toast.makeText(app, "策略组合已保存", Toast.LENGTH_SHORT).show();
                                    selectedGroup = editSlot;
                                    editingGroup = false;
                                    parent.renderAgain();
                                },
                                err -> {
                                    v.setEnabled(true);
                                    show(app, "保存失败", NativeActivity.error(err));
                                });
                    } catch (JSONException err) {
                        show(app, "参数无效", NativeActivity.error(err));
                    }
                }));
    }

    private static boolean isCta(JSONObject c) {
        if (c == null) return false;
        String e = message(c, "engine", "");
        return e.isEmpty() || "cta".equals(e);
    }

    private List<JSONObject> eligibleMemberChoices(int editingIndex, JSONObject template, List<JSONObject> choices) {
        List<JSONObject> eligible = new ArrayList<>();
        if (choices == null) return eligible;
        java.util.Set<String> usedIds = new java.util.HashSet<>();
        usedIds.add(editStrategyId);
        for (int i = 0; i < editMembers.size(); i++) {
            if (i == editingIndex) continue;
            String sid = message(editMembers.get(i), "strategy", editStrategyId);
            usedIds.add(sid.isBlank() ? editStrategyId : sid);
        }
        String templateRuntime = runtimeTag(template);
        for (JSONObject c : choices) {
            if (c != null && isCta(c) && templateRuntime.equals(runtimeTag(c))
                    && (c.optBoolean("multi_instance") || !usedIds.contains(c.optString("id")))) {
                eligible.add(c);
            }
        }
        return eligible;
    }

    private void openMemberEditor(int index, JSONObject template, List<JSONObject> choices) {
        JSONObject existing = index >= 0 ? editMembers.get(index) : new JSONObject();
        String templateRuntime = runtimeTag(template);
        List<JSONObject> eligible = eligibleMemberChoices(index, template, choices);
        String existingStrategy = index >= 0 ? message(existing, "strategy", editStrategyId) : "";
        String defaultNewStrategy = (template != null && template.optBoolean("multi_instance"))
                ? editStrategyId
                : (!eligible.isEmpty() ? eligible.get(0).optString("id") : editStrategyId);
        String initialStrat = index >= 0
                ? (existingStrategy.isBlank() ? editStrategyId : existingStrategy)
                : defaultNewStrategy;
        String[] selectedStrategy = { initialStrat };
        JSONObject initialChoice = findChoice(eligible, selectedStrategy[0]);
        if (initialChoice == null) initialChoice = findChoice(choices, selectedStrategy[0]);
        if (initialChoice == null) initialChoice = template;
        JSONObject[] currentChoice = { initialChoice };

        LinearLayout form = column(app);
        form.setPadding(dp(app, 18), dp(app, 8), dp(app, 18), 0);
        EditText nameInput = app.field(form, "成员标识（字母开头）", InputType.TYPE_CLASS_TEXT);
        nameInput.setText(existing.optString("name", ""));

        JSONObject params = copyJson(at(existing, "parameters"));
        boolean[] hasCash = { initialChoice != null && at(initialChoice, "parameters").has("initial_cash") };
        boolean anyCash = hasCash[0];
        for (JSONObject c : eligible) {
            if (at(c, "parameters").has("initial_cash")) { anyCash = true; break; }
        }
        LinearLayout cashBox = column(app);
        EditText cashInput = null;
        if (anyCash) {
            cashInput = app.field(cashBox, "初始资金 initial_cash（元）", InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
            Object c = params.opt("initial_cash");
            Object fallback = initialChoice != null ? at(at(initialChoice, "parameters"), "initial_cash").opt("default") : null;
            Object displayCash = (c == null || c == JSONObject.NULL) ? fallback : c;
            cashInput.setText(displayCash == null || displayCash == JSONObject.NULL ? "" : String.valueOf(displayCash));
            params.remove("initial_cash");
            cashBox.setVisibility(hasCash[0] ? View.VISIBLE : View.GONE);
        }
        EditText finalCash = cashInput;
        EditText[] codeRef = new EditText[1];
        EditText[] paramsRef = new EditText[1];

        boolean currentAvailable = findChoice(eligible, selectedStrategy[0]) != null;
        if (eligible.size() > 1 || (!eligible.isEmpty() && !currentAvailable)) {
            String initialLabel = currentAvailable && initialChoice != null
                    ? "[" + runtimeTag(initialChoice) + "] " + initialChoice.optString("name", initialChoice.optString("id"))
                    : (findChoice(choices, selectedStrategy[0]) != null
                        ? "[" + runtimeTag(initialChoice) + "] " + selectedStrategy[0] + "（当前不可用）"
                        : "[" + templateRuntime + "] " + selectedStrategy[0] + "（当前不可用）");
            LinearLayout pickRow = row(app);
            pickRow.setMinimumHeight(dp(app, 48));
            pickRow.addView(label(app, "成员策略", 14, MUTED, false), new LinearLayout.LayoutParams(0, -2, 1));
            TextView stratVal = label(app, initialLabel, 14, INK, true);
            pickRow.addView(stratVal);
            TextView chevron = caption(app, "  ›");
            chevron.setTextSize(20);
            pickRow.addView(chevron);
            action(pickRow, "成员策略", v -> {
                String[] optLabels = eligible.stream()
                        .map(c -> "[" + runtimeTag(c) + "] " + c.optString("name", c.optString("id")))
                        .toArray(String[]::new);
                app.showDialog(new AlertDialog.Builder(app).setTitle("选择成员策略").setItems(optLabels, (d, idx) -> {
                    JSONObject picked = eligible.get(idx);
                    String oldStrategyId = selectedStrategy[0];
                    JSONObject oldChoice = currentChoice[0];
                    selectedStrategy[0] = picked.optString("id");
                    currentChoice[0] = picked;
                    stratVal.setText("[" + runtimeTag(picked) + "] " + picked.optString("name", picked.optString("id")));
                    if (!selectedStrategy[0].equals(oldStrategyId)) {
                        String curCode = codeRef[0].getText().toString().strip();
                        String oldDefaultCode = joinArray(oldChoice != null ? oldChoice.optJSONArray("instruments") : null);
                        if (curCode.isEmpty() || splitCodes(curCode).equals(splitCodes(oldDefaultCode))) {
                            codeRef[0].setText(joinArray(picked.optJSONArray("instruments")));
                        }
                        paramsRef[0].setText("{}");
                        hasCash[0] = at(picked, "parameters").has("initial_cash");
                        if (finalCash != null) {
                            cashBox.setVisibility(hasCash[0] ? View.VISIBLE : View.GONE);
                            if (hasCash[0]) {
                                Object fallback = at(at(picked, "parameters"), "initial_cash").opt("default");
                                finalCash.setText(fallback == null || fallback == JSONObject.NULL ? "0" : String.valueOf(fallback));
                            } else {
                                finalCash.setText("");
                            }
                        }
                    }
                }));
            });
            form.addView(pickRow);
        }

        EditText codeInput = app.field(form, "证券代码（如 510300.SH）", InputType.TYPE_CLASS_TEXT);
        codeInput.setText(index >= 0
                ? joinArray(existing.optJSONArray("instruments"))
                : joinArray(initialChoice != null ? initialChoice.optJSONArray("instruments") : null));
        codeRef[0] = codeInput;
        if (anyCash) form.addView(cashBox);
        EditText paramsInput = multilineField(form, "其他参数（JSON 对象）", params.length() == 0 ? "{}" : params.toString(), 4);
        paramsRef[0] = paramsInput;
        ScrollView scroll = new ScrollView(app);
        scroll.addView(form);
        AlertDialog.Builder builder = new AlertDialog.Builder(app)
                .setTitle(index >= 0 ? "编辑成员" : "添加成员")
                .setView(scroll)
                .setNegativeButton("取消", null)
                .setPositiveButton("确定", (d, w) -> {
                    String mName = nameInput.getText().toString().strip();
                    if (!ParityLogic.isValidMemberName(mName)) { show(app, "成员名无效", "需以字母开头，仅含字母/数字/下划线"); return; }
                    try {
                        JSONObject pObj = new JSONObject(paramsInput.getText().toString().strip());
                        if (hasCash[0] && finalCash != null) {
                            String rawCash = finalCash.getText().toString().strip();
                            double cash = Double.parseDouble(rawCash);
                            if (!Double.isFinite(cash) || cash < 0) throw new IllegalArgumentException("初始资金须 >= 0");
                            pObj.put("initial_cash", cash);
                        }
                        JSONObject mem = new JSONObject();
                        mem.put("name", mName);
                        mem.put("strategy", selectedStrategy[0]);
                        mem.put("instruments", new JSONArray(splitCodes(codeInput.getText().toString())));
                        if (existing.has("benchmarks")) {
                            JSONArray benches = existing.optJSONArray("benchmarks");
                            if (benches != null) mem.put("benchmarks", new JSONArray(benches.toString()));
                        }
                        mem.put("parameters", pObj);
                        if (index >= 0) editMembers.set(index, mem);
                        else editMembers.add(mem);
                        parent.renderAgain();
                    } catch (Exception err) {
                        show(app, "成员参数错误", NativeActivity.error(err));
                    }
                });
        if (index >= 0) builder.setNeutralButton("移除", (d, w) -> { editMembers.remove(index); parent.renderAgain(); });
        app.showDialog(builder);
    }

    private void confirmDeleteGroup(String groupId, JSONObject def) {
        String rev = def.optString("revision", "");
        app.showDialog(new AlertDialog.Builder(app).setTitle("删除策略组合？")
                .setMessage("组合：" + message(def, "name", groupId) + "（" + groupId + "）\n存在分账台账时服务端会阻止删除。")
                .setNegativeButton("取消", null)
                .setPositiveButton("确认删除", (d, w) -> app.request(
                        api -> api.delete(GROUPS + "/" + Uri.encode(groupId) + "?revision=" + Uri.encode(rev)),
                        res -> {
                            Toast.makeText(app, "组合已删除", Toast.LENGTH_SHORT).show();
                            selectedGroup = "";
                            parent.renderAgain();
                        },
                        err -> show(app, "删除失败", NativeActivity.error(err)))));
    }

    private void chooseGroup(List<String> ids, JSONObject groupsMap, List<JSONObject> choices) {
        String[] labels = ids.stream().map(id -> {
            JSONObject d = at(groupsMap, id);
            return d.length() > 0
                    ? "[" + groupRuntimeTag(d, choices) + "] " + message(d, "name", id) + " (" + id + ")"
                    : id;
        }).toArray(String[]::new);
        app.showDialog(new AlertDialog.Builder(app).setTitle("选择策略组").setItems(labels, (d, i) -> {
            selectedGroup = ids.get(i);
            standaloneLaunch = false;
            serverPreview = null;
            serverPreviewBody = null;
            serverPreviewOpId = "";
            takeoverInputs.clear();
            memberLaunchOverrides.clear();
            draftExpectedVersion = "";
            draftExpectedGroupRev = "";
            launchInstrumentsFromDraft = false;
            launchBenchmarksFromDraft = false;
            pendingApplyGroupDraft = false;
            startDraft = null;
            reuseRegistration = false;
            launchDefaultsLoaded = false;
            launchStrategyId = "";
            launchInstruments = "";
            launchBenchmarks = "";
            launchParams.clear();
            pollStoppedOnError = false;
            lastOpState = null;
            lastOpMessage = "";
            parent.renderAgain();
        }));
    }

    private PendingOp readPending(String groupId) {
        if (groupId == null || groupId.isBlank()) return null;
        String key = ParityLogic.operationStorageKey(app.origin().toString(), app.username(), groupId);
        String raw = app.getPreferences(Context.MODE_PRIVATE).getString(key, "");
        if (raw.isBlank()) return null;
        try {
            JSONObject o = new JSONObject(raw);
            return new PendingOp(o.getString("operation_id"), o.getString("group_id"),
                    o.getString("action"), o.optString("run_id", ""),
                    o.optString("summary", ""), o.optBoolean("stop_timeout", false),
                    o.optString("fallback_timeout_op_id", ""));
        } catch (JSONException ignored) { return null; }
    }

    @SuppressLint("ApplySharedPref")
    private boolean persistPending(PendingOp op) {
        String key = ParityLogic.operationStorageKey(app.origin().toString(), app.username(), op.groupId());
        try {
            JSONObject o = NativeApi.object("operation_id", op.operationId(), "group_id", op.groupId(),
                    "action", op.action(), "run_id", op.runId(), "summary", op.summary(),
                    "stop_timeout", op.stopTimeout(),
                    "fallback_timeout_op_id", op.fallbackTimeoutOpId() == null ? "" : op.fallbackTimeoutOpId());
            return app.getPreferences(Context.MODE_PRIVATE).edit().putString(key, o.toString()).commit();
        } catch (JSONException err) { return false; }
    }

    private void clearOrRestorePending(PendingOp op) {
        if (op.fallbackTimeoutOpId() != null && !op.fallbackTimeoutOpId().isBlank()) {
            PendingOp stored = readPending(op.groupId());
            if (stored != null && normalizeOpId(stored.operationId()).equals(normalizeOpId(op.operationId()))) {
                persistPending(new PendingOp(op.fallbackTimeoutOpId(), op.groupId(), "stop",
                        op.runId(), "停止运行 " + op.runId(), true, ""));
            }
            return;
        }
        clearPending(op.groupId(), op.operationId());
    }

    @SuppressLint("ApplySharedPref")
    private void clearPending(String groupId, String opId) {
        PendingOp stored = readPending(groupId);
        if (stored == null || !normalizeOpId(stored.operationId()).equals(normalizeOpId(opId))) return;
        String key = ParityLogic.operationStorageKey(app.origin().toString(), app.username(), groupId);
        app.getPreferences(Context.MODE_PRIVATE).edit().remove(key).commit();
    }

    private void copyableDialog(String title, String content) {
        LinearLayout box = column(app);
        box.setPadding(dp(app, 18), dp(app, 10), dp(app, 18), 0);
        copyableBox(box, title, content);
        app.showDialog(new AlertDialog.Builder(app).setTitle(title).setView(box).setPositiveButton("关闭", null));
    }

    private static String normalizeOpId(String id) {
        return id == null ? "" : id.replace("-", "").toLowerCase(Locale.ROOT);
    }

    private static List<String> collectGroupIds(JSONObject groupsMap, String currentGroup) {
        List<String> list = new ArrayList<>();
        if (currentGroup != null && !currentGroup.isBlank()) list.add(currentGroup);
        for (String key : keys(groupsMap)) if (!list.contains(key)) list.add(key);
        return list;
    }

    private static List<String> collectFreeSlots(JSONObject groupsData) {
        List<String> free = new ArrayList<>();
        if (groupsData == null) return free;
        JSONArray slots = groupsData.optJSONArray("slots");
        JSONObject map = at(groupsData, "groups");
        if (slots != null) for (int i = 0; i < slots.length(); i++) {
            String slot = slots.optString(i);
            if (!slot.isBlank() && !map.has(slot)) free.add(slot);
        }
        return free;
    }

    static String runtimeTag(JSONObject obj) {
        if (obj == null) return "wtpy";
        String rt = message(obj, "runtime", "");
        if ("wtgo".equals(rt)) return "wtgo";
        if ("unknown".equals(rt)) return "unknown";
        return "wtpy";
    }

    private static String groupRuntimeTag(JSONObject groupDef, List<JSONObject> choices) {
        if (groupDef != null) {
            String rt = message(groupDef, "runtime", "");
            if (!rt.isBlank()) {
                return runtimeTag(groupDef);
            }
            String sid = message(groupDef, "strategy", "");
            if (!sid.isBlank() && choices != null) {
                for (JSONObject c : choices) {
                    if (sid.equals(c.optString("id"))) return runtimeTag(c);
                }
            }
        }
        return "wtpy";
    }

    private static JSONObject findChoice(List<JSONObject> choices, String id) {
        if (choices == null) return null;
        for (JSONObject c : choices) if (id.equals(c.optString("id"))) return c;
        return null;
    }

    private static Object parseTypedParam(String value, JSONObject spec) {
        String type = spec.optString("type");
        if ("string".equals(type)) {
            if (value.isBlank()) {
                Object def = spec.opt("default");
                if (def != null && def != JSONObject.NULL && "".equals(String.valueOf(def))) return "";
                throw new IllegalArgumentException(message(spec, "label", "参数") + "不能为空");
            }
            return value;
        }
        if (value.isBlank()) throw new IllegalArgumentException(message(spec, "label", "参数") + "不能为空");
        double n = Double.parseDouble(value);
        if (!Double.isFinite(n) || n < spec.optDouble("min", Double.NEGATIVE_INFINITY)
                || n > spec.optDouble("max", Double.POSITIVE_INFINITY)) {
            throw new IllegalArgumentException(message(spec, "label", "参数") + "超出允许范围");
        }
        if ("integer".equals(type)) {
            if (n != Math.rint(n)) throw new IllegalArgumentException(message(spec, "label", "参数") + "需为整数");
            return (long) n;
        }
        return n;
    }

    private static String joinArray(JSONArray arr) {
        if (arr == null) return "";
        List<String> items = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) items.add(arr.optString(i));
        return String.join(", ", items);
    }

    private static List<String> splitCodes(String raw) {
        List<String> list = new ArrayList<>();
        if (raw == null) return list;
        for (String s : raw.split("[,，\\s]+")) if (!s.isBlank()) list.add(s.strip());
        return list;
    }

    private static JSONObject copyJson(JSONObject src) {
        try { return new JSONObject(src.toString()); }
        catch (JSONException ignored) { return new JSONObject(); }
    }

    private static String formatSchedule(JSONObject def) {
        String start = def.isNull("start") ? "" : def.optString("start", "");
        String stop = def.isNull("stop") ? "" : def.optString("stop", "");
        if (start.isBlank() && stop.isBlank() && !def.optBoolean("guard")) return "";
        String wd = def.optString("weekdays", "");
        StringBuilder days = new StringBuilder();
        for (int i = 0; i < Math.min(7, wd.length()); i++) if (wd.charAt(i) == '1') days.append(WEEKDAY_LABELS[i]);
        return "计划：" + (days.length() > 0 ? "周" + days + " " : "")
                + (start.isBlank() ? "" : start + "启动 ") + (stop.isBlank() ? "" : stop + "停止 ")
                + (def.optBoolean("guard") ? "异常守护" : "");
    }

    private static String executionModeLabel(String mode) {
        return switch (mode) {
            case "read_only" -> "只读观察";
            case "local_paper" -> "本地仿真";
            case "qmt_counter" -> "QMT 柜台";
            default -> mode.isBlank() ? "未指定" : mode;
        };
    }

    private static String runStateLabel(String state) {
        return switch (state) {
            case "unregistered" -> "未登记";
            case "stopped" -> "已停止";
            case "starting" -> "启动中";
            case "awaiting_report" -> "等待上报";
            case "running" -> "运行中";
            case "stopping" -> "停止中";
            case "unknown" -> "待核实";
            default -> state;
        };
    }

    private static boolean isDeterministicRejection(NativeApi.ResponseError err) {
        if (err.status == 400 || err.status == 403 || err.status == 422) return true;
        if (err.status != 409) return false;
        return List.of("group_running", "python_unavailable", "wtgo_unavailable", "strategy_required", "strategy_unavailable",
                "strategy_version_unavailable", "deployment_missing", "execution_target_changed",
                "automation_pin_changed", "allocation_route_mismatch", "admission_paused",
                "web_restart_required", "operation_pending", "stop_not_timed_out",
                "cli_force_stop_unsupported", "wrong_group", "invalid_member", "group_changed",
                "market_closing", "market_not_ready", "writer_pending", "account_busy",
                "manual_only", "operation_key_conflict").contains(err.code);
    }

    private static String opStateLabel(String state) {
        return switch (state) {
            case "accepted" -> "已受理";
            case "running" -> "执行中";
            case "succeeded" -> "已完成";
            case "failed" -> "失败";
            default -> "待核实";
        };
    }
}
