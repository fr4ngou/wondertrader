package io.guanheng.android;

import android.app.AlertDialog;
import android.widget.CheckBox;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.List;

import static io.guanheng.android.NativeAppearance.*;
import static io.guanheng.android.NativeMarketData.*;
import static io.guanheng.android.NativePanels.*;

final class NativeSettingsScreen {
    private enum Page {
        HOME("设置"), SERVICES("服务管理"), CONNECTIONS("上游连接"), CONFIG("配置文件"), RECEIPTS("归档回执"),
        LOGS("服务日志"), SECURITY("登录与安全");
        final String title;
        Page(String title) { this.title = title; }
    }
    private static final String STATUS = "/admin/api/status";
    private static final String[] SERVICE_IDS = {"web", "wt_monitor", "observation", "collection"};
    private static final String[] SERVICE_NAMES = {"观衡 Web", "WT 监控", "市场观察", "行情采集"};
    private final NativeActivity app;
    private Page page = Page.HOME;

    NativeSettingsScreen(NativeActivity app) { this.app = app; }

    void header(LinearLayout root) {
        if (!app.managementAvailable && page != Page.SECURITY) page = Page.HOME;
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

    void render(LinearLayout body) {
        switch (page) {
            case HOME -> home(body);
            case SERVICES -> services(body);
            case CONNECTIONS -> connections(body);
            case CONFIG -> configuration(body);
            case RECEIPTS -> receipts(body);
            case LOGS -> logMenu(body);
            case SECURITY -> security(body);
        }
    }

    private void management(LinearLayout body) {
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
            signal.setText("● 已连接服务器");
            signal.setTextColor(DOWN);
            metric(serviceRow, "QMT 行情", state(at(upstreams, "fullpush")), INK, 14);
            metric(serviceRow, "WT 服务", state(at(services, "wt_monitor")), INK, 14);
        }, failure -> {
            signal.setText("状态待核对");
            serviceRow.addView(app.hint(NativeActivity.error(failure)));
        });
        section(body, "系统管理");
        LinearLayout management = panel(body);
        menu(management, "服务管理", "", NativeIcon.Kind.LAYERS, () -> open(Page.SERVICES));
        menu(management, "上游连接", "", NativeIcon.Kind.PULSE, () -> open(Page.CONNECTIONS));
        menu(management, "配置文件", "", NativeIcon.Kind.FILE, () -> open(Page.CONFIG));
        menu(management, "归档回执", "", NativeIcon.Kind.HISTORY, () -> open(Page.RECEIPTS));
        menu(management, "服务日志", "", NativeIcon.Kind.FILE, () -> open(Page.LOGS));
    }

    private void home(LinearLayout body) {
        if (app.managementAvailable) management(body);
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
        new AlertDialog.Builder(app).setTitle("默认首页").setSingleChoiceItems(titles, app.defaultTab().ordinal(), (dialog, index) -> {
            app.setDefaultTab(tabs[index]);
            dialog.dismiss();
            open(Page.HOME);
        }).setNegativeButton("取消", null).show();
    }

    private void services(LinearLayout body) {
        TextView note = app.hint("正在读取服务状态…");
        body.addView(note);
        app.request(api -> api.get(STATUS), data -> {
            note.setVisibility(android.view.View.GONE);
            JSONObject services = at(data, "services");
            LinearLayout list = panel(body);
            for (int i = 0; i < SERVICE_IDS.length; i++) {
                JSONObject info = at(services, SERVICE_IDS[i]);
                String value = state(info);
                entry(list, SERVICE_NAMES[i], value, () -> show(app, "服务状态", value + "\n" + message(info, "reason", "没有附加状态说明")));
            }
            autostart(body);
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void connections(LinearLayout body) {
        section(body, "当前服务器");
        LinearLayout server = panel(body);
        server.addView(app.hint(app.origin().toString()));
        entry(server, "切换服务器", "", app::changeServer);
        section(body, "上游状态");
        TextView note = app.hint("正在读取连接…");
        body.addView(note);
        app.request(api -> api.get(STATUS), data -> {
            note.setVisibility(android.view.View.GONE);
            JSONObject items = at(data, "upstreams");
            String[] names = {"业务与账户", "策略执行", "行情推送"};
            String[] keys = {"business", "strategy", "fullpush"};
            LinearLayout panel = panel(body);
            for (int i = 0; i < keys.length; i++) {
                JSONObject info = at(items, keys[i]);
                entry(panel, names[i], state(info), () -> show(app, "连接状态", message(info, "reason", state(info))));
            }
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void configuration(LinearLayout body) {
        LinearLayout options = panel(body);
        TextView version = app.hint("正在读取配置版本…");
        options.addView(version);
        app.request(api -> api.get("/admin/api/config"), result -> {
            version.setText("已保存版本  " + result.optString("version")
                    + (result.optBoolean("web_restart_required") ? " · 服务待重启" : ""));
            entry(options, "导出配置", "JSON", () -> app.request(api -> api.get("/admin/api/config/export"),
                    data -> app.saveConfig(data.toString()), failure -> version.setText(NativeActivity.error(failure))));
        }, failure -> version.setText(NativeActivity.error(failure)));
        autostart(body);
    }

    private void receipts(LinearLayout body) {
        TextView note = app.hint("正在读取归档回执…");
        body.addView(note);
        app.request(api -> api.get("/admin/api/collection/receipts"), result -> {
            List<JSONObject> receipts = rows(result, "receipts");
            note.setText(receipts.isEmpty() ? "暂无归档回执" : "最近回执  " + receipts.size());
            for (JSONObject item : receipts) entry(body, NativeBacktestReport.day(item.optString("day")), item.optString("state"),
                    () -> show(app, "归档回执", "日期  " + NativeBacktestReport.day(item.optString("day"))
                            + "\n状态  " + message(item, "state", "待核对") + "\n完成项  " + message(item, "completed_count", "—")
                            + " / " + message(item, "total_count", "—")));
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void logMenu(LinearLayout body) {
        TextView output = app.hint("选择服务查看最近的日志");
        LinearLayout list = panel(body);
        for (int i = 0; i < SERVICE_IDS.length; i++) {
            String key = SERVICE_IDS[i];
            entry(list, SERVICE_NAMES[i], "", () -> {
                output.setText("正在读取日志…");
                app.request(api -> api.get("/admin/api/logs/" + key), data -> {
                    String log = data.optString("log");
                    output.setText(log.isBlank() ? "此服务暂无日志" : log);
                }, failure -> output.setText(NativeActivity.error(failure)));
            });
        }
        output.setTextIsSelectable(true);
        body.addView(output);
    }

    private void security(LinearLayout body) {
        LinearLayout account = panel(body);
        entry(account, "当前用户", app.username(), null);
        entry(account, "服务器地址", app.origin().toString(), app::changeServer);
        account.addView(button(app, "退出当前设备", false, view -> new AlertDialog.Builder(app).setTitle("退出当前设备？")
                .setNegativeButton("取消", null).setPositiveButton("退出", (dialog, which) -> app.logout()).show()));
    }

    private void autostart(LinearLayout body) {
        section(body, "服务自启");
        LinearLayout panel = panel(body);
        TextView note = app.hint("正在读取配置…");
        panel.addView(note);
        app.request(api -> api.get("/admin/api/config"), current -> {
            JSONArray chosen = at(current, "config").optJSONArray("autostart_services");
            if (chosen == null) { note.setText("此部署暂未公开自启配置"); return; }
            note.setText("应用于下次启动");
            CheckBox[] boxes = new CheckBox[3];
            for (int i = 0; i < boxes.length; i++) {
                CheckBox box = new CheckBox(app);
                box.setText(SERVICE_NAMES[i + 1] + "自启");
                box.setMinHeight(dp(app, 48));
                for (int j = 0; j < chosen.length(); j++) if (SERVICE_IDS[i + 1].equals(chosen.optString(j))) box.setChecked(true);
                panel.addView(box);
                boxes[i] = box;
            }
            panel.addView(button(app, "保存自启设置", true, view -> {
                JSONArray next = new JSONArray();
                for (int i = 0; i < boxes.length; i++) if (boxes[i].isChecked()) next.put(SERVICE_IDS[i + 1]);
                view.setEnabled(false);
                note.setText("正在保存设置…");
                app.request(api -> api.write("PUT", "/admin/api/config", NativeApi.object("version", current.getLong("version"),
                                "config", NativeApi.object("autostart_services", next))),
                        saved -> note.setText("自启设置已保存。重新打开可核对。"),
                        failure -> note.setText("保存未确认，请重新读取配置。"));
            }));
        }, failure -> note.setText(NativeActivity.error(failure)));
    }

    private void open(Page page) { this.page = page; app.touchSession(); app.open(NativeActivity.Tab.SETTINGS); }
    private static String state(JSONObject info) {
        return switch (info.optString("state")) {
            case "ready", "running" -> "运行中"; case "stopped" -> "已停止"; case "starting" -> "启动中";
            case "disabled" -> "未启用"; case "unconfigured" -> "未配置"; case "waiting" -> "等待上游";
            case "degraded" -> "连接异常"; default -> "状态待核对";
        };
    }
}
