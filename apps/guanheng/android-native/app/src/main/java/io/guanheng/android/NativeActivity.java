package io.guanheng.android;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.graphics.Insets;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.view.inputmethod.InputMethodManager;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedDispatcher;

import org.json.JSONObject;

import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.function.Consumer;

import static io.guanheng.android.NativeAppearance.*;

public final class NativeActivity extends Activity {
    enum Tab {
        MARKET("行情", NativeIcon.Kind.MARKET), STRATEGY("策略", NativeIcon.Kind.LAYERS),
        BACKTEST("回测", NativeIcon.Kind.HISTORY), ACCOUNT("账户", NativeIcon.Kind.WALLET),
        SETTINGS("设置", NativeIcon.Kind.SETTINGS);
        final String title;
        final NativeIcon.Kind icon;
        Tab(String title, NativeIcon.Kind icon) { this.title = title; this.icon = icon; }
    }

    @FunctionalInterface
    interface Work<T> {
        T run(NativeApi api) throws Exception;
    }

    private final ExecutorService requests = Executors.newFixedThreadPool(3);
    private final Handler timer = new Handler(Looper.getMainLooper());
    private final Runnable expiry = () -> verifySession(false, () -> { });
    private LinearLayout root;
    private NativeApi api;
    private Tab tab = Tab.MARKET;
    private long generation;
    private long lastActivity;
    private boolean resumed;
    private boolean signedIn;
    boolean managementAvailable;
    private boolean loginInterrupted;
    private boolean loginPending;
    private boolean needsRecheck;
    private String username;
    private NativeMarketScreen market;
    private NativeBacktestScreen backtest;
    private NativeStrategyScreen strategy;
    private NativeAccountScreen account;
    private NativeSettingsScreen settings;
    private boolean returningToAccount;
    private String exportJson;
    private NativeApi exportSession;
    private static final int EXPORT_CONFIG = 901;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        root = column(this);
        root.setBackgroundColor(CANVAS);
        root.setFocusableInTouchMode(true);
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                Insets inset = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout()
                        | WindowInsets.Type.ime());
                view.setPadding(inset.left, inset.top, inset.right, inset.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(root);
        if (Build.VERSION.SDK_INT >= 33) {
            setRecentsScreenshotEnabled(false);
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::back);
        }
        try {
            ServerOrigin origin = ServerOrigin.fromAddress(
                    getPreferences(MODE_PRIVATE).getString("server", ""), BuildConfig.DEBUG);
            signIn(origin, "");
        } catch (IllegalArgumentException invalidAddress) {
            serverForm();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        if (loginInterrupted && api != null) {
            loginInterrupted = false;
            signIn(api.origin, "请重新提交登录");
        } else if (signedIn && needsRecheck) verifySession(true, () -> open(tab));
    }

    @Override
    protected void onPause() {
        resumed = false;
        timer.removeCallbacks(expiry);
        if (loginPending) loginInterrupted = true;
        if (signedIn) {
            needsRecheck = true;
            generation++;
            root.removeAllViews();
            root.addView(text(this, "正在核对登录状态…", 18, false));
        }
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        timer.removeCallbacks(expiry);
        if (api != null) api.close();
        requests.shutdownNow();
        super.onDestroy();
    }

    private void serverForm() {
        LinearLayout form = form("连接观衡", "输入观衡服务器的访问地址");
        EditText address = field(form, "服务器地址", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setHint(BuildConfig.DEBUG ? "http://127.0.0.1:19120" : "https://gh.example.com");
        if (api != null) address.setText(api.origin.toString());
        form.addView(button(this, "连接", true, view -> {
            try {
                ServerOrigin origin = ServerOrigin.fromAddress(address.getText().toString(), BuildConfig.DEBUG);
                getPreferences(MODE_PRIVATE).edit().putString("server", origin.toString()).apply();
                hideKeyboard();
                signIn(origin, "");
            } catch (IllegalArgumentException failure) {
                address.setError("请输入完整地址。正式连接使用 HTTPS");
            }
        }));
        if (BuildConfig.DEBUG) form.addView(hint("模拟器可通过 adb reverse 连接本机测试服务。"));
    }

    private void signIn(ServerOrigin origin, String message) {
        if (api != null) api.close();
        api = new NativeApi(origin);
        signedIn = false;
        loginPending = false;
        needsRecheck = false;
        timer.removeCallbacks(expiry);
        LinearLayout fields = form("登录观衡", origin.toString());
        EditText user = field(fields, "用户名", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        EditText password = field(fields, "密码", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        TextView status = hint(message);
        fields.addView(status);
        fields.addView(button(this, "登录", true, view -> {
            String name = user.getText().toString().trim();
            String credential = password.getText().toString();
            if (name.isEmpty() || credential.isEmpty()) {
                status.setText("请输入用户名和密码");
                return;
            }
            view.setEnabled(false);
            loginPending = true;
            status.setText("正在登录…");
            hideKeyboard();
            request(client -> client.login(name, credential), result -> {
                loginPending = false;
                password.setText("");
                signedIn = true;
                onSession(result);
                market = new NativeMarketScreen(this);
                backtest = new NativeBacktestScreen(this);
                strategy = new NativeStrategyScreen(this);
                account = new NativeAccountScreen(this);
                settings = new NativeSettingsScreen(this);
                returningToAccount = false;
                open(defaultTab());
            }, failure -> {
                loginPending = false;
                view.setEnabled(true);
                status.setText(error(failure));
            });
        }));
        fields.addView(button(this, "更换服务器", false, view -> serverForm()));
    }

    private void onSession(JSONObject data) {
        username = data.optString("username");
        managementAvailable = data.optBoolean("management_available", false);
        timer.removeCallbacks(expiry);
        long delay = Math.max(500L, (long) (data.optDouble("expires_in_seconds", 30) * 1000) + 1000L);
        if (resumed) timer.postDelayed(expiry, delay);
    }

    private void verifySession(boolean foreground, Runnable success) {
        if (!signedIn || !resumed) return;
        request(client -> client.session(false), data -> {
            onSession(data);
            needsRecheck = false;
            success.run();
        }, failure -> {
            if (isExpired(failure)) expired();
            else {
                if (!foreground) {
                    generation++;
                    needsRecheck = true;
                }
                LinearLayout issue = form("无法核对登录状态", error(failure));
                issue.addView(button(this, "重试", true, view -> verifySession(true, () -> open(tab))));
                issue.addView(button(this, "重新登录", false, view -> signIn(api.origin, "")));
            }
        });
    }

    void open(Tab next) {
        if (!signedIn || !resumed) return;
        tab = next;
        generation++;
        root.removeAllViews();
        switch (next) {
            case MARKET -> market.header(root);
            case STRATEGY -> strategy.header(root);
            case BACKTEST -> backtest.header(root);
            case ACCOUNT -> account.header(root);
            case SETTINGS -> settings.header(root);
        }
        ScrollView scroll = new ScrollView(this);
        scroll.setFillViewport(true);
        LinearLayout body = column(this);
        if (next != Tab.MARKET) body.setPadding(dp(this, 14), dp(this, 6), dp(this, 14), dp(this, 12));
        scroll.addView(body);
        root.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        switch (next) {
            case MARKET -> market.render(body, scroll);
            case STRATEGY -> strategy.render(body);
            case BACKTEST -> backtest.render(body);
            case ACCOUNT -> account.render(body);
            case SETTINGS -> settings.render(body);
        }
        divider(root);
        LinearLayout nav = row(this);
        nav.setBackgroundColor(CANVAS);
        for (Tab entry : Tab.values()) {
            int color = entry == next ? ACCENT : MUTED;
            LinearLayout item = column(this);
            item.setGravity(Gravity.CENTER);
            NativeIcon icon = new NativeIcon(this, entry.icon, color, 23);
            item.addView(icon, dp(this, 27), dp(this, 29));
            TextView label = text(this, entry.title, 11, entry == next);
            label.setTextColor(color);
            label.setGravity(Gravity.CENTER);
            item.addView(label, -1, -2);
            action(item, entry.title, view -> {
                touchSession();
                if (tab == Tab.MARKET && entry != tab) market.rememberScroll();
                if (tab != entry) open(entry);
            });
            item.setSelected(entry == next);
            nav.addView(item, new LinearLayout.LayoutParams(0, dp(this, 55), 1));
        }
        root.addView(nav, -1, -2);
    }

    void changeServer() {
        new AlertDialog.Builder(this).setTitle("切换服务器")
                .setMessage("切换前会清除当前 App 会话，行情和回测查询会重新读取。")
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton("继续", (dialog, which) -> {
                    api.close();
                    api = null;
                    signedIn = false;
                    timer.removeCallbacks(expiry);
                    getPreferences(MODE_PRIVATE).edit().remove("server").apply();
                    serverForm();
                }).show();
    }

    void logout() {
        request(client -> client.write("POST", "/v1/auth/logout", null),
                result -> signIn(api.origin, "已退出当前设备"),
                failure -> signIn(api.origin, "已清除本机会话。服务端未确认退出。"));
    }

    String username() { return username; }
    ServerOrigin origin() { return api.origin; }

    Tab defaultTab() {
        try { return Tab.valueOf(getPreferences(MODE_PRIVATE).getString("default-tab", Tab.MARKET.name())); }
        catch (IllegalArgumentException invalid) { return Tab.MARKET; }
    }

    void setDefaultTab(Tab tab) { getPreferences(MODE_PRIVATE).edit().putString("default-tab", tab.name()).apply(); }

    void newBacktest(String id, String version) {
        backtest.newFor(id, version);
        touchSession();
        open(Tab.BACKTEST);
    }

    void openMarket(NativeMarketData.Security security) {
        returningToAccount = true;
        market.select(security);
    }

    boolean returnToAccount() {
        if (!returningToAccount) return false;
        returningToAccount = false;
        open(Tab.ACCOUNT);
        return true;
    }

    @SuppressWarnings("deprecation")
    void saveConfig(String json) {
        exportJson = json;
        exportSession = api;
        Intent save = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType("application/json").putExtra(Intent.EXTRA_TITLE, "guanheng.json");
        try { startActivityForResult(save, EXPORT_CONFIG); }
        catch (android.content.ActivityNotFoundException missingPicker) {
            exportJson = null;
            exportSession = null;
            Toast.makeText(this, "此设备无法选择保存位置", Toast.LENGTH_LONG).show();
        }
    }

    @Override @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode != EXPORT_CONFIG) return;
        String payload = exportJson;
        boolean sameSession = signedIn && exportSession == api;
        exportJson = null;
        exportSession = null;
        if (!sameSession || payload == null || resultCode != RESULT_OK || data == null || data.getData() == null) return;
        android.net.Uri target = data.getData();
        requests.execute(() -> {
            String message = "配置文件已保存";
            try (OutputStream file = getContentResolver().openOutputStream(target, "wt")) {
                if (file == null) throw new java.io.IOException();
                file.write(payload.getBytes(StandardCharsets.UTF_8));
            } catch (java.io.IOException | SecurityException failure) { message = "配置保存失败，请重新选择位置"; }
            String result = message;
            runOnUiThread(() -> Toast.makeText(this, result, Toast.LENGTH_LONG).show());
        });
    }

    void touchSession() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastActivity < 30_000 && lastActivity != 0) return;
        lastActivity = now;
        NativeApi client = api;
        requests.execute(() -> {
            try {
                JSONObject state = client.session(true);
                runOnUiThread(() -> { if (api == client && resumed && signedIn) onSession(state); });
            } catch (Exception failure) {
                if (isExpired(failure)) runOnUiThread(() -> { if (api == client && resumed && signedIn) expired(); });
            }
        });
    }

    <T> void request(Work<T> action, Consumer<T> success, Consumer<Exception> failed) {
        request(action, success, failed, true);
    }

    <T> void requestForSession(Work<T> action, Consumer<T> success, Consumer<Exception> failed) {
        request(action, success, failed, false);
    }

    void refreshBacktest() {
        if (tab == Tab.BACKTEST && resumed && signedIn) open(Tab.BACKTEST);
    }

    private <T> void request(Work<T> action, Consumer<T> success, Consumer<Exception> failed, boolean screenBound) {
        NativeApi current = api;
        long issued = generation;
        requests.execute(() -> {
            try {
                T result = action.run(current);
                runOnUiThread(() -> {
                    if (acceptsResult(current, issued, screenBound)) success.accept(result);
                });
            } catch (Exception error) {
                runOnUiThread(() -> {
                    if (acceptsResult(current, issued, screenBound)) {
                        if (resumed && signedIn && isExpired(error)) expired();
                        else failed.accept(error);
                    }
                });
            }
        });
    }

    private boolean acceptsResult(NativeApi current, long issued, boolean screenBound) {
        return api == current && !isDestroyed() && (screenBound ? resumed && generation == issued : signedIn);
    }

    private static boolean isExpired(Exception error) {
        return error instanceof NativeApi.ResponseError response && response.status == 401;
    }

    private void expired() {
        signIn(api.origin, "会话已失效，请重新登录");
    }

    static String error(Exception failure) {
        if (failure instanceof java.net.SocketTimeoutException) return "请求超时，请稍后重试";
        if (failure instanceof java.net.ConnectException) return "无法连接观衡服务器";
        if (failure instanceof javax.net.ssl.SSLException) return "服务器证书或 HTTPS 连接无效";
        if (failure instanceof org.json.JSONException || failure instanceof ClassCastException) return "服务器响应格式无效";
        return failure.getMessage() == null ? "操作暂时不可用" : failure.getMessage();
    }

    private LinearLayout form(String title, String description) {
        generation++;
        root.removeAllViews();
        ScrollView scroll = new ScrollView(this);
        LinearLayout outer = column(this);
        outer.setPadding(dp(this, 20), dp(this, 28), dp(this, 20), dp(this, 18));
        scroll.addView(outer);
        root.addView(scroll, -1, -1);
        outer.addView(text(this, title, 29, true));
        outer.addView(hint(description));
        LinearLayout fields = card(this);
        outer.addView(fields);
        return fields;
    }

    EditText field(LinearLayout container, String label, int inputType) {
        container.addView(hint(label));
        EditText edit = new EditText(this);
        edit.setContentDescription(label);
        edit.setInputType(inputType);
        edit.setSingleLine();
        edit.setTextColor(INK);
        edit.setMinHeight(dp(this, 48));
        container.addView(edit, -1, -2);
        return edit;
    }

    TextView hint(String value) {
        TextView note = text(this, value, 14, false);
        note.setPadding(0, dp(this, 5), 0, dp(this, 9));
        note.setTextColor(MUTED);
        return note;
    }

    void hideKeyboard() {
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        root.requestFocus();
    }

    @Override
    @android.annotation.SuppressLint("GestureBackNavigation")
    @SuppressWarnings("deprecation")
    public void onBackPressed() { back(); }

    private void back() {
        if (signedIn && tab == Tab.MARKET && market.back()) return;
        if (signedIn && tab == Tab.STRATEGY && strategy.back()) return;
        if (signedIn && tab == Tab.BACKTEST && backtest.back()) return;
        if (signedIn && tab == Tab.SETTINGS && settings.back()) return;
        if (signedIn && tab != Tab.MARKET) open(Tab.MARKET);
        else finish();
    }
}
