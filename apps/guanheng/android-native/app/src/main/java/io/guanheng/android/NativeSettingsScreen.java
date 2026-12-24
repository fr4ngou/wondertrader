package io.guanheng.android;

import android.app.AlertDialog;
import android.text.InputType;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Locale;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeSettingsScreen {
    private enum Page {
        HOME("设置"), SERVICES("服务管理"), CONNECTIONS("上游连接"), COLLECTION("行情采集与补数"),
        WT_MONITOR("WT 策略服务"), OBSERVATION_CFG("市场观察配置"), CONFIG("配置文件"),
        LOGS("日志与诊断"), SECURITY("登录与安全");
        final String title;
        Page(String title) { this.title = title; }
    }

    private static final String STATUS = "/admin/api/status";
    private static final String[] SERVICE_IDS = {"wt_monitor", "observation", "collection"};
    private static final String[] SERVICE_NAMES = {"WtMonSvr", "市场观察", "采集服务"};
    private static final String[] ALL_LOG_IDS = {"web", "wt_monitor", "observation", "collection"};
    private static final String[] ALL_LOG_NAMES = {"观衡 Web", "WtMonSvr", "市场观察", "采集服务"};
    private static final String[] ROLES = {"business", "fullpush", "strategy"};
    private static final String[] ROLE_NAMES = {"业务只读", "全推只读", "策略交易"};

    private final NativeActivity app;
    private final NativeCollectionView collectionView;
    private Page page = Page.HOME;
    private String selectedRole = "business";
    private String lastCsr = "";
    private JSONObject lastExit;
    private String selectedLogUnit = "web";
    private String lastLogText = "选择服务查看最近的日志";
    private String pendingImportText;
    private String pendingImportError;

    NativeSettingsScreen(NativeActivity app) {
        this.app = app;
        this.collectionView = new NativeCollectionView(app, this);
    }

    void header(LinearLayout root) {
        LinearLayout bar = toolbar(root, page.title, page == Page.HOME ? null : this::back);
        if (page == Page.HOME) {
            NativeIcon brand = new NativeIcon(app, NativeIcon.Kind.BRAND, ACCENT, 23);
            bar.addView(brand, 0, new LinearLayout.LayoutParams(dp(app, 30), dp(app, 48)));
        }
        icon(bar, NativeIcon.Kind.REFRESH, "刷新设置", INK, () -> open(page));
    }

    boolean back() {
        if (page == Page.HOME) return false;
        open(Page.HOME);
        return true;
    }

    void onConfigFilePicked(String jsonText, String errorMsg) {
        page = Page.CONFIG;
        if (errorMsg != null && !errorMsg.isBlank()) {
            pendingImportText = null;
            pendingImportError = errorMsg;
            return;
        }
        pendingImportError = null;
        pendingImportText = jsonText;
    }

    void render(LinearLayout body) {
        switch (page) {
            case HOME -> home(body);
            case SERVICES -> services(body);
            case CONNECTIONS -> connections(body);
            case COLLECTION -> collectionView.render(body);
            case WT_MONITOR -> wtMonitorConfig(body);
            case OBSERVATION_CFG -> observationConfig(body);
            case CONFIG -> configuration(body);
            case LOGS -> logMenu(body);
            case SECURITY -> security(body);
        }
    }

    private void home(LinearLayout body) {
        boolean mgmt = app.managementAvailable();
        if (lastExit != null && isExitPending(lastExit.optString("state"))) {
            LinearLayout banner = warningBanner(body, "系统停机核对进行中",
                    "当前处于任务排空状态（" + lastExit.optString("state") + "），新策略启动与回测已被暂停。", AMBER);
            buttonRow(banner, button(app, "查看停机核对", true, v -> showExitDialog(lastExit)));
        }

        if (mgmt) {
            LinearLayout surface = panel(body);
            LinearLayout line = row(app);
            line.addView(new NativeIcon(app, NativeIcon.Kind.PULSE, DOWN, 20), dp(app, 29), dp(app, 42));
            line.addView(label(app, "系统状态", 16, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
            TextView signal = label(app, "正在核对", 13, MUTED, true);
            line.addView(signal);
            line.addView(caption(app, "  ›"));
            action(line, "查看系统状态", view -> open(Page.SERVICES));
            surface.addView(line);
            LinearLayout serviceRow = row(app);
            surface.addView(serviceRow);
            app.request(api -> api.get(STATUS), data -> {
                JSONObject upstreams = at(data, "upstreams");
                JSONObject services = at(data, "services");
                JSONObject exit = at(data, "exit");
                if (isExitPending(exit.optString("state"))) {
                    lastExit = exit;
                } else {
                    lastExit = null;
                }
                signal.setText("● 已连接服务器");
                signal.setTextColor(DOWN);
                metric(serviceRow, "QMT 行情", stateLabel(at(upstreams, "fullpush")), INK, 14);
                metric(serviceRow, "WT 服务", stateLabel(at(services, "wt_monitor")), INK, 14);
                metric(serviceRow, "行情采集", stateLabel(at(services, "collection")), INK, 14);
            }, failure -> {
                signal.setText("状态待核对");
                serviceRow.addView(app.hint(NativeActivity.error(failure)));
            });

            section(body, "系统管理");
            LinearLayout management = panel(body);
            menu(management, "服务管理与启停", "基础服务/批量", NativeIcon.Kind.LAYERS, () -> open(Page.SERVICES));
            menu(management, "上游网关连接", "探测/接入/轮换", NativeIcon.Kind.PULSE, () -> open(Page.CONNECTIONS));
            menu(management, "行情采集与补数", "归档/区间补数", NativeIcon.Kind.HISTORY, () -> open(Page.COLLECTION));
            menu(management, "WT 策略服务", "端口/策略组/控制开关", NativeIcon.Kind.LAYERS, () -> open(Page.WT_MONITOR));
            menu(management, "市场观察配置", "并发/目录刷新", NativeIcon.Kind.MARKET, () -> open(Page.OBSERVATION_CFG));
            menu(management, "配置文件", "导入/导出/自启", NativeIcon.Kind.FILE, () -> open(Page.CONFIG));
            menu(management, "日志与诊断", "日志/诊断包下载", NativeIcon.Kind.FILE, () -> open(Page.LOGS));
        } else {
            warningBanner(body, "系统管理未启用", "当前账号或部署模式未启用系统管理功能，仅可使用偏好设置与登录安全。", MUTED);
        }

        section(body, "偏好设置");
        LinearLayout preferences = panel(body);
        menu(preferences, "默认首页", app.defaultTab().title, NativeIcon.Kind.MARKET, this::chooseHome);
        menu(preferences, "外观主题", "深色", NativeIcon.Kind.SETTINGS, null);
        menu(preferences, "登录与安全", app.username(), NativeIcon.Kind.LOCK, () -> open(Page.SECURITY));
    }

    private void menu(LinearLayout parent, String title, String value, NativeIcon.Kind kind, Runnable action) {
        LinearLayout item = entry(parent, title, value, action);
        item.addView(new NativeIcon(app, kind, MUTED, 17), 0, new LinearLayout.LayoutParams(dp(app, 30), dp(app, 46)));
    }

    private void chooseHome() {
        NativeActivity.Tab[] tabs = NativeActivity.Tab.values();
        String[] titles = new String[tabs.length];
        for (int i = 0; i < tabs.length; i++) titles[i] = tabs[i].title;
        app.showDialog(new AlertDialog.Builder(app).setTitle("默认首页").setSingleChoiceItems(titles, app.defaultTab().ordinal(), (dialog, index) -> {
            app.setDefaultTab(tabs[index]);
            dialog.dismiss();
            open(Page.HOME);
        }).setNegativeButton("取消", null));
    }

    private void services(LinearLayout body) {
        TextView note = app.hint("正在读取服务状态…");
        body.addView(note);
        app.request(api -> api.get(STATUS), data -> {
            note.setVisibility(android.view.View.GONE);
            JSONObject exit = at(data, "exit");
            if (isExitPending(exit.optString("state"))) {
                lastExit = exit;
                LinearLayout banner = warningBanner(body, "停机核对进行中：" + exit.optString("state"),
                        "请完成确认停止或恢复任务准入。", AMBER);
                buttonRow(banner, button(app, "查看停机核对", true, v -> showExitDialog(exit)));
            } else {
                lastExit = null;
            }

            LinearLayout batch = panel(body);
            batch.addView(caption(app, "批量控制（基础服务：WtMonSvr、市场观察、采集服务）"));
            buttonRow(batch,
                    button(app, "启动基础服务", true, v -> batchStart(v)),
                    button(app, "停止基础服务", false, v -> prepareBatchStop(v)));

            String exitState = message(exit, "state", "");
            JSONObject services = at(data, "services");
            section(body, "服务明细");
            for (int i = 0; i < SERVICE_IDS.length; i++) {
                String id = SERVICE_IDS[i];
                String display = SERVICE_NAMES[i];
                JSONObject info = at(services, id);
                serviceCard(body, id, display, info, exitState);
            }
            JSONObject webInfo = at(services, "web");
            if (webInfo.length() > 0) {
                section(body, "服务端宿主");
                LinearLayout webCard = panel(body);
                entry(webCard, "观衡 Web", stateLabel(webInfo), () -> show(app, "观衡 Web",
                        stateLabel(webInfo) + "\n" + message(webInfo, "reason", "由启动器守护管理")));
            }
            autostart(body);
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void serviceCard(LinearLayout body, String id, String display, JSONObject info, String exitState) {
        LinearLayout card = panel(body);
        String rawState = info.optString("state", "unknown");
        LinearLayout head = row(app);
        head.addView(label(app, display, 16, INK, true), new LinearLayout.LayoutParams(0, -2, 1));
        head.addView(badge(app, stateLabel(info), stateColor(rawState)));
        card.addView(head);
        int pid = info.optInt("pid", 0);
        if (pid > 0) card.addView(caption(app, "PID: " + pid));
        String reason = message(info, "reason", "");
        if (!reason.isBlank()) card.addView(app.hint(reason));
        int retry = info.optInt("retry_in_seconds", 0);
        if (retry > 0) card.addView(caption(app, "下次重试：" + retry + " 秒后"));

        boolean exitPending = isExitPending(exitState);
        boolean allowRecoveryStart = "wt_monitor".equals(id)
                && ("waiting".equals(exitState) || "prepared".equals(exitState));
        boolean running = List.of("ready", "running", "starting", "waiting", "degraded", "backoff", "stop_timeout").contains(rawState);
        boolean unconfigured = "unconfigured".equals(rawState) || "disabled".equals(rawState);
        Button startBtn = button(app, "启动", true, v -> {
            v.setEnabled(false);
            app.request(api -> api.postAdmin("/admin/api/services/" + id + "/start", new JSONObject()),
                    res -> {
                        Toast.makeText(app, "已请求启动 " + display, Toast.LENGTH_SHORT).show();
                        open(Page.SERVICES);
                    },
                    err -> {
                        v.setEnabled(true);
                        show(app, "启动 " + display + " 失败", NativeActivity.error(err));
                    });
        });
        startBtn.setEnabled(!unconfigured && !"stopping".equals(rawState) && (!exitPending || allowRecoveryStart));
        Button stopBtn = button(app, "starting".equals(rawState) ? "取消启动" : "停止", false, v -> confirmStopService(id, display));
        stopBtn.setEnabled(running && !"stopping".equals(rawState) && !exitPending);
        buttonRow(card, startBtn, stopBtn);
    }

    void confirmStopService(String id, String display) {
        String warning = "collection".equals(id)
                ? "盘中全推采集、正式归档和手工补数将停止调度。"
                : "其他服务将继续运行。";
        app.showDialog(new AlertDialog.Builder(app).setTitle("停止 " + display)
                .setMessage(warning)
                .setNegativeButton("取消", null)
                .setPositiveButton("确认停止", (d, w) -> app.request(
                        api -> api.postAdmin("/admin/api/services/" + id + "/stop", new JSONObject()),
                        res -> {
                            if (!res.optBoolean("stopped", true)) {
                                show(app, "停止超时", display + " 退出超时，请检查日志。");
                            } else {
                                Toast.makeText(app, display + " 已停止", Toast.LENGTH_SHORT).show();
                            }
                            open(page);
                        },
                        err -> show(app, "停止 " + display + " 失败", NativeActivity.error(err)))));
    }

    void quickServiceButtons(LinearLayout parent, String id, String display) {
        buttonRow(parent,
                button(app, "启动 " + display, false, v -> app.request(
                        api -> api.postAdmin("/admin/api/services/" + id + "/start", new JSONObject()),
                        res -> { Toast.makeText(app, "已请求启动 " + display, Toast.LENGTH_SHORT).show(); open(page); },
                        err -> show(app, "启动失败", NativeActivity.error(err)))),
                button(app, "停止 " + display, false, v -> confirmStopService(id, display)));
    }

    private void batchStart(android.view.View btn) {
        btn.setEnabled(false);
        app.request(api -> api.postAdmin("/admin/api/services/all/start", new JSONObject()),
                res -> {
                    JSONObject skipped = at(res, "skipped");
                    if (skipped.length() > 0) {
                        StringBuilder sb = new StringBuilder("已跳过未启用或未配置的服务：\n");
                        for (String k : keys(skipped)) sb.append("• ").append(k).append("：").append(skipped.optString(k)).append('\n');
                        show(app, "批量启动结果", sb.toString().trim());
                    } else {
                        Toast.makeText(app, "已请求启动全部基础服务", Toast.LENGTH_SHORT).show();
                    }
                    open(Page.SERVICES);
                },
                err -> { btn.setEnabled(true); show(app, "批量启动失败", NativeActivity.error(err)); });
    }

    private void prepareBatchStop(android.view.View btn) {
        btn.setEnabled(false);
        app.request(api -> api.postAdmin("/admin/api/system/exit/prepare", NativeApi.object("close", false)),
                res -> {
                    lastExit = res;
                    btn.setEnabled(true);
                    showExitDialog(res);
                },
                err -> { btn.setEnabled(true); show(app, "停机核对失败", NativeActivity.error(err)); });
    }

    private void showExitDialog(JSONObject exit) {
        String state = exit.optString("state", "unknown");
        JSONObject activity = at(exit, "activity");
        StringBuilder msg = new StringBuilder("核对状态：").append(state).append('\n');
        if (activity.length() > 0) {
            if (activity.optBoolean("wt_running")) msg.append("• WT 策略正在运行\n");
            if (activity.optBoolean("archiving")) msg.append("• 行情归档正在执行\n");
            if (activity.optBoolean("wt_unknown")) msg.append("• 无法确认 WT 服务状态\n");
            if (activity.optBoolean("web_unknown")) msg.append("• 无法确认 Web 活动状态\n");
            if (!activity.optBoolean("complete", true)) msg.append("• 活动核对尚未完成\n");
            appendArray(msg, "活跃策略", activity.optJSONArray("active_strategies"));
            appendArray(msg, "运行回测", activity.optJSONArray("backtest_tasks"));
            appendArray(msg, "待核对操作", activity.optJSONArray("pending_operations"));
        }
        JSONArray remaining = exit.optJSONArray("remaining");
        if (remaining != null && remaining.length() > 0) appendArray(msg, "未完成停止", remaining);

        boolean canContinue = "prepared".equals(state) || "stop_timeout".equals(state);
        AlertDialog.Builder builder = new AlertDialog.Builder(app)
                .setTitle("批量停止基础服务核对")
                .setMessage(msg.toString().trim())
                .setNeutralButton("恢复任务准入", (d, w) -> app.request(
                        api -> api.postAdmin("/admin/api/system/exit/cancel", NativeApi.object("close", false)),
                        res -> { lastExit = null; Toast.makeText(app, "已恢复任务准入", Toast.LENGTH_SHORT).show(); open(page); },
                        err -> show(app, "恢复失败", NativeActivity.error(err))))
                .setNegativeButton("关闭提示", (d, w) -> open(page));
        if (canContinue) {
            builder.setPositiveButton("确认停止基础服务", (d, w) -> app.request(
                    api -> api.postAdmin("/admin/api/system/exit/continue", NativeApi.object("close", false)),
                    res -> {
                        if ("completed".equals(res.optString("state"))) {
                            lastExit = null;
                            Toast.makeText(app, "基础服务已停止并恢复准入", Toast.LENGTH_LONG).show();
                        } else {
                            lastExit = res;
                            showExitDialog(res);
                        }
                        open(page);
                    },
                    err -> show(app, "停止失败", NativeActivity.error(err))));
        } else {
            builder.setPositiveButton("重新核对", (d, w) -> app.request(
                    api -> api.postAdmin("/admin/api/system/exit/prepare", NativeApi.object("close", false)),
                    res -> { lastExit = res; showExitDialog(res); },
                    err -> show(app, "核对失败", NativeActivity.error(err))));
        }
        app.showDialog(builder);
    }

    private void connections(LinearLayout body) {
        section(body, "当前服务器");
        LinearLayout server = panel(body);
        server.addView(app.hint(app.origin().toString()));
        entry(server, "切换服务器", "", app::changeServer);

        section(body, "上游连接状态");
        LinearLayout statusBox = panel(body);
        Button probeBtn = button(app, "探测连接", true, v -> {
            v.setEnabled(false);
            app.request(api -> api.postAdmin("/admin/api/upstreams/probe", new JSONObject()),
                    res -> { Toast.makeText(app, "已完成上游探测", Toast.LENGTH_SHORT).show(); open(Page.CONNECTIONS); },
                    err -> { v.setEnabled(true); show(app, "探测失败", NativeActivity.error(err)); });
        });
        buttonRow(statusBox, probeBtn);
        TextView note = app.hint("正在读取连接…");
        statusBox.addView(note);
        app.request(api -> api.get(STATUS), data -> {
            note.setVisibility(android.view.View.GONE);
            JSONObject items = at(data, "upstreams");
            for (int i = 0; i < ROLES.length; i++) {
                JSONObject info = at(items, ROLES[i]);
                String detail = stateLabel(info);
                String route = message(info, "active_trade_route", "");
                if ("local_paper".equals(route)) detail += " · 本地仿真";
                else if ("qmt_counter".equals(route)) detail += " · QMT 柜台";
                if (info.has("rtt_ms")) detail += " · " + info.optInt("rtt_ms") + "ms";
                String roleName = ROLE_NAMES[i];
                entry(statusBox, roleName, detail, () -> show(app, roleName,
                        "状态：" + stateLabel(info)
                                + "\n交易路由：" + (route.isBlank() ? "—" : route)
                                + "\n账户环境：" + message(info, "account_environment", "—")
                                + "\n探测时延：" + (info.has("rtt_ms") ? info.optInt("rtt_ms") + " ms" : "—")
                                + "\n时钟偏差：" + (info.isNull("clock_offset_ms") || !info.has("clock_offset_ms") ? "—" : info.optInt("clock_offset_ms") + " ms")
                                + "\n代理版本：" + message(info, "proxy_build", "—")
                                + "\n说明：" + message(info, "reason", "正常")));
            }
        }, failure -> note.setText(NativeActivity.error(failure)));

        // Registration & activation
        section(body, "凭据接入与证书激活");
        LinearLayout reg = panel(body);
        int roleIdx = "fullpush".equals(selectedRole) ? 1 : "strategy".equals(selectedRole) ? 2 : 0;
        entry(reg, "目标角色", ROLE_NAMES[roleIdx] + " (" + selectedRole + ")", () -> app.showDialog(new AlertDialog.Builder(app)
                .setTitle("选择上游角色").setSingleChoiceItems(ROLE_NAMES, roleIdx, (d, i) -> {
                    selectedRole = ROLES[i];
                    lastCsr = "";
                    d.dismiss();
                    open(Page.CONNECTIONS);
                })));

        section(reg, "同机凭据接入");
        EditText localDir = app.field(reg, "同机四文件凭据目录（绝对路径）", InputType.TYPE_CLASS_TEXT);
        EditText localSha = app.field(reg, "CA SHA-256 指纹（64 位十六进制）", InputType.TYPE_CLASS_TEXT);
        EditText localHost = app.field(reg, "Proxy 主机名（可选）", InputType.TYPE_CLASS_TEXT);
        EditText localPort = app.field(reg, "Proxy 端口（可选，1–65535）", InputType.TYPE_CLASS_NUMBER);
        buttonRow(reg, button(app, "接入本机凭据", true, v -> {
            String dir = localDir.getText().toString().strip();
            String sha = localSha.getText().toString().strip().toLowerCase(Locale.ROOT);
            String host = localHost.getText().toString().strip();
            String portStr = localPort.getText().toString().strip();
            if (dir.isEmpty() || !ParityLogic.isValidHex(sha, 64)) {
                show(app, "参数无效", "请填写绝对目录路径与 64 位小写 CA SHA-256 指纹。");
                return;
            }
            if (host.isEmpty() != portStr.isEmpty()) {
                show(app, "参数无效", "Proxy 主机名与端口需同时填写或同时留空。");
                return;
            }
            try {
                JSONObject payload = NativeApi.object("directory", dir, "ca_sha256", sha);
                if (!host.isEmpty()) {
                    int port = Integer.parseInt(portStr);
                    if (port < 1 || port > 65535) throw new NumberFormatException();
                    payload.put("server", host);
                    payload.put("port", port);
                }
                v.setEnabled(false);
                app.request(api -> api.postAdmin("/admin/api/connections/" + selectedRole + "/local", payload),
                        res -> {
                            show(app, "接入成功", "版本 " + res.optInt("version") + " · " + res.optString("endpoint"));
                            open(Page.CONNECTIONS);
                        },
                        err -> { v.setEnabled(true); show(app, "接入失败", NativeActivity.error(err)); });
            } catch (Exception err) {
                show(app, "参数无效", NativeActivity.error(err));
            }
        }));

        section(reg, "跨机接入与证书轮换");
        buttonRow(reg,
                button(app, "生成/查看 CSR", false, v -> fetchCsr(false)),
                button(app, "创建轮换 CSR", false, v -> app.showDialog(new AlertDialog.Builder(app)
                        .setTitle("轮换 CSR？").setMessage("将生成新的待签发密钥与 CSR。")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("确定", (d, w) -> fetchCsr(true)))));
        if (!lastCsr.isBlank()) copyableBox(reg, "待签发 CSR", lastCsr);
        EditText actHost = app.field(reg, "Proxy 服务器地址", InputType.TYPE_CLASS_TEXT);
        EditText actPort = app.field(reg, "Proxy 端口（1–65535）", InputType.TYPE_CLASS_NUMBER);
        EditText actSha = app.field(reg, "CA SHA-256（64 位十六进制）", InputType.TYPE_CLASS_TEXT);
        EditText actCert = multilineField(reg, "签发的客户端证书（PEM）", "", 3);
        EditText actCa = multilineField(reg, "CA 公钥证书（PEM）", "", 3);
        buttonRow(reg, button(app, "核验并激活", true, v -> {
            try {
                String host = actHost.getText().toString().strip();
                int port = Integer.parseInt(actPort.getText().toString().strip());
                String sha = actSha.getText().toString().strip().toLowerCase(Locale.ROOT);
                String cert = actCert.getText().toString().trim();
                String ca = actCa.getText().toString().trim();
                if (host.isEmpty() || port < 1 || port > 65535 || !ParityLogic.isValidHex(sha, 64)
                        || cert.isEmpty() || ca.isEmpty()) {
                    show(app, "参数不完整", "请核对地址、端口、64 位 CA 指纹与 PEM 证书内容。");
                    return;
                }
                JSONObject payload = NativeApi.object("server", host, "port", port, "ca_sha256", sha,
                        "certificate", cert, "ca", ca);
                v.setEnabled(false);
                app.request(api -> api.postAdmin("/admin/api/connections/" + selectedRole + "/activate", payload),
                        res -> {
                            show(app, "激活成功", "版本 " + res.optInt("version") + " · " + res.optString("endpoint"));
                            open(Page.CONNECTIONS);
                        },
                        err -> { v.setEnabled(true); show(app, "激活失败", NativeActivity.error(err)); });
            } catch (Exception err) {
                show(app, "激活参数无效", NativeActivity.error(err));
            }
        }));
    }

    private void fetchCsr(boolean rotate) {
        app.request(api -> api.postAdmin("/admin/api/connections/" + selectedRole + "/csr",
                        NativeApi.object("rotate", rotate)),
                res -> {
                    lastCsr = res.optString("csr", "");
                    open(Page.CONNECTIONS);
                },
                err -> show(app, "获取 CSR 失败", NativeActivity.error(err)));
    }

    private void wtMonitorConfig(LinearLayout body) {
        TextView note = app.hint("正在读取 WT 策略服务配置…");
        body.addView(note);
        app.request(api -> api.get("/admin/api/config"), current -> {
            note.setVisibility(android.view.View.GONE);
            long version = current.optLong("version");
            JSONObject cfg = at(current, "config");
            if (current.optBoolean("web_restart_required")) {
                warningBanner(body, "需要重启观衡 Web", "当前保存的配置版本与运行版本不一致，请从启动器重启服务端生效。", AMBER);
            }
            LinearLayout card = panel(body);
            card.addView(caption(app, "配置版本：" + version + " · 运行版本：" + current.optLong("running_version")));
            quickServiceButtons(card, "wt_monitor", "WtMonSvr");
            EditText portEdit = app.field(card, "WtMonSvr 端口（1–65535）", InputType.TYPE_CLASS_NUMBER);
            portEdit.setText(String.valueOf(cfg.optInt("wt_monitor_port", 8080)));
            CheckBox allowBox = new CheckBox(app);
            allowBox.setText("允许观衡启停在线策略组");
            allowBox.setChecked(cfg.optBoolean("allow_group_control"));
            card.addView(allowBox);
            EditText stratRoot = app.field(card, "策略部署目录（绝对路径）", InputType.TYPE_CLASS_TEXT);
            stratRoot.setText(cfg.optString("strategy_root", ""));
            EditText btRoot = app.field(card, "回测结果目录（绝对路径）", InputType.TYPE_CLASS_TEXT);
            btRoot.setText(cfg.optString("backtest_archive_root", ""));
            EditText strategiesJson = multilineField(card, "受管策略组登记（JSON）",
                    prettyJson(at(cfg, "strategies")), 5);
            buttonRow(card, button(app, "保存 WT 服务配置", true, v -> {
                try {
                    int port = Integer.parseInt(portEdit.getText().toString().strip());
                    JSONObject strategies = new JSONObject(strategiesJson.getText().toString().strip());
                    JSONObject next = NativeApi.object(
                            "wt_monitor_port", port,
                            "allow_group_control", allowBox.isChecked(),
                            "strategy_root", stratRoot.getText().toString().strip(),
                            "backtest_archive_root", btRoot.getText().toString().strip(),
                            "strategies", strategies);
                    saveConfigPatch(version, next, v);
                } catch (Exception err) {
                    show(app, "参数无效", NativeActivity.error(err));
                }
            }));
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void observationConfig(LinearLayout body) {
        TextView note = app.hint("正在读取市场观察配置…");
        body.addView(note);
        app.request(api -> api.get("/admin/api/config"), current -> {
            note.setVisibility(android.view.View.GONE);
            long version = current.optLong("version");
            JSONObject obs = at(at(current, "config"), "observation");
            LinearLayout card = panel(body);
            card.addView(caption(app, "配置版本：" + version));
            quickServiceButtons(card, "observation", "市场观察");
            buttonRow(card, button(app, "刷新证券目录", false, v -> app.request(
                    api -> api.postAdmin("/admin/api/observations/catalog", new JSONObject()),
                    res -> Toast.makeText(app, "已触发证券目录刷新", Toast.LENGTH_SHORT).show(),
                    err -> show(app, "刷新目录失败", NativeActivity.error(err)))));
            EditText workers = app.field(card, "并行任务数（max_workers）", InputType.TYPE_CLASS_NUMBER);
            workers.setText(String.valueOf(obs.optInt("max_workers", 6)));
            EditText timeout = app.field(card, "单次请求超时（秒）",
                    InputType.TYPE_CLASS_NUMBER | InputType.TYPE_NUMBER_FLAG_DECIMAL);
            double timeoutVal = obs.optDouble("request_timeout_sec", 20.0);
            if (!Double.isFinite(timeoutVal)) timeoutVal = 20.0;
            timeout.setText(timeoutVal == Math.rint(timeoutVal)
                    ? String.valueOf((long) timeoutVal)
                    : String.valueOf(timeoutVal));
            EditText overlap = app.field(card, "历史重查天数（overlap_days）", InputType.TYPE_CLASS_NUMBER);
            overlap.setText(String.valueOf(obs.optInt("overlap_days", 7)));
            EditText tasksJson = multilineField(card, "任务配置（JSON）", prettyJson(at(obs, "tasks")), 4);
            buttonRow(card, button(app, "保存市场观察配置", true, v -> {
                try {
                    double parsedTimeout = Double.parseDouble(timeout.getText().toString().strip());
                    if (!Double.isFinite(parsedTimeout) || parsedTimeout <= 0) {
                        throw new IllegalArgumentException("单次请求超时须为正数");
                    }
                    JSONObject nextObs = NativeApi.object(
                            "max_workers", Integer.parseInt(workers.getText().toString().strip()),
                            "request_timeout_sec", parsedTimeout,
                            "overlap_days", Integer.parseInt(overlap.getText().toString().strip()),
                            "tasks", new JSONObject(tasksJson.getText().toString().strip()));
                    saveConfigPatch(version, NativeApi.object("observation", nextObs), v);
                } catch (Exception err) {
                    show(app, "参数无效", NativeActivity.error(err));
                }
            }));
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void configuration(LinearLayout body) {
        if (pendingImportError != null) {
            warningBanner(body, "配置文件读取失败", pendingImportError + "（当前服务器配置未改动）", RED);
            pendingImportError = null;
        }
        LinearLayout options = panel(body);
        TextView versionText = app.hint("正在读取配置版本…");
        options.addView(versionText);
        app.request(api -> api.get("/admin/api/config"), result -> {
            long version = result.optLong("version");
            versionText.setText("已保存版本 " + version + " · 运行版本 " + result.optLong("running_version")
                    + (result.optBoolean("web_restart_required") ? " · 服务待重启" : ""));
            entry(options, "导出配置", "JSON", () -> app.request(
                    api -> api.get("/admin/api/config/export"),
                    data -> app.saveConfig(prettyJson(data)),
                    failure -> show(app, "导出失败", NativeActivity.error(failure))));
            entry(options, "导入配置", "从文件选择", app::pickJsonFile);

            if (pendingImportText != null) {
                renderPendingImport(body, version, pendingImportText);
            }
        }, failure -> versionText.setText(NativeActivity.error(failure)));
        autostart(body);
    }

    private void renderPendingImport(LinearLayout body, long currentVersion, String raw) {
        try {
            JSONObject bundle = new JSONObject(raw);
            String summary = "目标配置版本：" + currentVersion + "\n包含字段：" + String.join("、", keys(bundle));
            LinearLayout card = warningBanner(body, "已选择待导入配置文件", summary, ACCENT);
            buttonRow(card,
                    button(app, "取消导入", false, v -> { pendingImportText = null; open(Page.CONFIG); }),
                    button(app, "确认导入配置", true, v -> {
                        v.setEnabled(false);
                        app.request(api -> api.postAdmin("/admin/api/config/import",
                                        NativeApi.object("version", currentVersion, "bundle", bundle)),
                                res -> {
                                    pendingImportText = null;
                                    Toast.makeText(app, "配置已导入，新版本 " + res.optLong("version"), Toast.LENGTH_LONG).show();
                                    open(Page.CONFIG);
                                },
                                err -> {
                                    v.setEnabled(true);
                                    app.showDialog(new AlertDialog.Builder(app).setTitle("导入失败（原配置已保留）")
                                            .setMessage(NativeActivity.error(err))
                                            .setNegativeButton("关闭", null)
                                            .setPositiveButton("重新加载配置", (d, w) -> open(Page.CONFIG)));
                                });
                    }));
        } catch (JSONException badJson) {
            pendingImportText = null;
            warningBanner(body, "配置文件格式无效", "所选文件不是有效的 JSON 对象，已保留当前配置。", RED);
        }
    }

    private void logMenu(LinearLayout body) {
        LinearLayout list = panel(body);
        buttonRow(list, button(app, "下载诊断包 (ZIP)", true, v -> {
            v.setEnabled(false);
            app.request(api -> api.downloadBytes("/admin/api/diagnostics", "application/zip",
                            16 * 1024 * 1024, "guanheng-manager-diagnostics.zip"),
                    res -> {
                        v.setEnabled(true);
                        app.saveBytes(res.bytes(), "application/zip", res.filename(), "诊断包已保存");
                    },
                    err -> {
                        v.setEnabled(true);
                        show(app, "下载诊断包失败", NativeActivity.error(err));
                    });
        }));
        TextView output = app.hint(lastLogText);
        for (int i = 0; i < ALL_LOG_IDS.length; i++) {
            String key = ALL_LOG_IDS[i];
            String title = ALL_LOG_NAMES[i];
            entry(list, title, key.equals(selectedLogUnit) ? "已选" : "", () -> {
                selectedLogUnit = key;
                output.setText("正在读取 " + title + " 日志…");
                app.request(api -> api.get("/admin/api/logs/" + key), data -> {
                    String log = data.optString("log");
                    lastLogText = log.isBlank() ? title + " 暂无日志" : log;
                    output.setText(lastLogText);
                }, failure -> output.setText(NativeActivity.error(failure)));
            });
        }
        output.setTextIsSelectable(true);
        output.setTypeface(android.graphics.Typeface.MONOSPACE);
        output.setTextSize(11);
        LinearLayout outCard = panel(body);
        outCard.addView(output);
    }

    private void security(LinearLayout body) {
        LinearLayout account = panel(body);
        entry(account, "当前用户", app.username(), null);
        entry(account, "服务器地址", app.origin().toString(), app::changeServer);

        section(body, "修改密码");
        LinearLayout pwdCard = panel(body);
        pwdCard.addView(caption(app, "新密码需为 15–256 位字符。修改后全部设备需重新登录。"));
        EditText curPwd = app.field(pwdCard, "当前密码", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        EditText newPwd = app.field(pwdCard, "新密码（15–256 位）", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        EditText confirmPwd = app.field(pwdCard, "确认新密码", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        TextView pwdStatus = app.hint("");
        pwdCard.addView(pwdStatus);
        buttonRow(pwdCard, button(app, "修改密码并退出全部设备", true, v -> {
            String cur = curPwd.getText().toString();
            String next = newPwd.getText().toString();
            String confirm = confirmPwd.getText().toString();
            if (cur.isEmpty()) { pwdStatus.setText("请输入当前密码"); return; }
            if (!ParityLogic.isValidNewPassword(next)) { pwdStatus.setText("新密码长度需在 15 至 256 个字符之间"); return; }
            if (!next.equals(confirm)) { pwdStatus.setText("两次输入的新密码不一致"); return; }
            app.showDialog(new AlertDialog.Builder(app).setTitle("确认修改密码？")
                    .setMessage("修改成功后，所有已登录设备（含 Web 与本机）都需要使用新密码重新登录。")
                    .setNegativeButton("取消", null)
                    .setPositiveButton("确认修改", (d, w) -> {
                        v.setEnabled(false);
                        pwdStatus.setText("正在提交修改…");
                        app.changePassword(cur, next, err -> {
                            v.setEnabled(true);
                            pwdStatus.setText(err);
                        });
                    }));
        }));

        section(body, "登录会话");
        LinearLayout sess = panel(body);
        buttonRow(sess,
                button(app, "退出当前设备", false, v -> app.showDialog(new AlertDialog.Builder(app).setTitle("退出当前设备？")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("退出", (dialog, which) -> app.logout()))),
                button(app, "退出全部设备", false, v -> app.showDialog(new AlertDialog.Builder(app).setTitle("退出全部设备？")
                        .setMessage("Web 与其他 Android 设备的会话都将立即失效。")
                        .setNegativeButton("取消", null)
                        .setPositiveButton("全部退出", (dialog, which) -> app.logoutAll()))));
    }

    private void autostart(LinearLayout body) {
        section(body, "服务自启");
        LinearLayout card = panel(body);
        TextView note = app.hint("正在读取配置…");
        card.addView(note);
        app.request(api -> api.get("/admin/api/config"), current -> {
            JSONArray chosen = at(current, "config").optJSONArray("autostart_services");
            if (chosen == null) { note.setText("此部署暂未公开自启配置"); return; }
            long version = current.optLong("version");
            note.setText("应用于下次启动（版本 " + version + "）");
            CheckBox[] boxes = new CheckBox[SERVICE_IDS.length];
            for (int i = 0; i < boxes.length; i++) {
                CheckBox box = new CheckBox(app);
                box.setText(SERVICE_NAMES[i] + "自启");
                box.setMinHeight(dp(app, 48));
                for (int j = 0; j < chosen.length(); j++) if (SERVICE_IDS[i].equals(chosen.optString(j))) box.setChecked(true);
                card.addView(box);
                boxes[i] = box;
            }
            buttonRow(card, button(app, "保存自启设置", true, view -> {
                JSONArray next = new JSONArray();
                for (int i = 0; i < boxes.length; i++) if (boxes[i].isChecked()) next.put(SERVICE_IDS[i]);
                try {
                    saveConfigPatch(version, NativeApi.object("autostart_services", next), view);
                } catch (JSONException err) {
                    show(app, "参数无效", NativeActivity.error(err));
                }
            }));
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    void saveConfigPatch(long version, JSONObject patch, android.view.View btn) {
        btn.setEnabled(false);
        app.request(api -> {
                    JSONObject body = NativeApi.object("version", version, "config", patch);
                    return api.write("PUT", "/admin/api/config", body);
                },
                saved -> {
                    String msg = "已保存，新版本 " + saved.optLong("version")
                            + (saved.optBoolean("web_restart_required") ? "（需重启 Web 生效）" : "");
                    Toast.makeText(app, msg, Toast.LENGTH_LONG).show();
                    open(page);
                },
                err -> {
                    btn.setEnabled(true);
                    app.showDialog(new AlertDialog.Builder(app).setTitle("保存未确认")
                            .setMessage(NativeActivity.error(err))
                            .setNegativeButton("关闭", null)
                            .setPositiveButton("重新加载配置", (d, w) -> open(page)));
                });
    }

    void reopenCurrent() { open(page); }
    private void open(Page next) { this.page = next; app.touchSession(); app.open(NativeActivity.Tab.SETTINGS); }

    private static boolean isExitPending(String state) {
        return List.of("prepared", "waiting", "stopping", "resuming", "stop_timeout").contains(state);
    }

    private static void appendArray(StringBuilder sb, String title, JSONArray arr) {
        if (arr == null || arr.length() == 0) return;
        List<String> list = new ArrayList<>();
        for (int i = 0; i < arr.length(); i++) {
            JSONObject obj = arr.optJSONObject(i);
            if (obj != null) {
                String id = message(obj, "group_id",
                        message(obj, "strategy", message(obj, "id", message(obj, "key", message(obj, "operation_id", "")))));
                String st = message(obj, "state", "");
                if (!id.isBlank() && !st.isBlank()) list.add(id + "(" + st + ")");
                else if (!id.isBlank()) list.add(id);
                else if (!st.isBlank()) list.add(st);
                else list.add("项 " + (i + 1));
            } else {
                String s = arr.optString(i, "");
                if (!s.isBlank()) list.add(s);
            }
        }
        sb.append("• ").append(title).append("（").append(arr.length()).append("）：").append(String.join("、", list)).append('\n');
    }

    private static String prettyJson(JSONObject obj) {
        try { return obj.toString(2); } catch (JSONException ignored) { return "{}"; }
    }

    private static String stateLabel(JSONObject info) {
        return switch (info.optString("state")) {
            case "ready", "running" -> "运行中";
            case "stopped" -> "已停止";
            case "starting" -> "启动中";
            case "stopping" -> "停止中";
            case "stop_timeout" -> "退出超时";
            case "disabled" -> "未启用";
            case "unconfigured" -> "未配置";
            case "waiting" -> "等待上游";
            case "degraded" -> "连接异常";
            case "backoff", "circuit_open" -> "退避重试";
            case "unreachable" -> "不可达";
            default -> "状态待核对";
        };
    }

    private static int stateColor(String raw) {
        return switch (raw) {
            case "ready", "running" -> DOWN;
            case "starting", "waiting", "backoff" -> AMBER;
            case "degraded", "unreachable", "circuit_open", "stop_timeout" -> RED;
            default -> MUTED;
        };
    }
}
