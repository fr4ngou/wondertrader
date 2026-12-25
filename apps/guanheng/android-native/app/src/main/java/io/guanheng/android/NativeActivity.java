package io.guanheng.android;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.content.Intent;
import android.graphics.Insets;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.text.InputType;
import android.text.method.PasswordTransformationMethod;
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

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;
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

    private static final int EXPORT_FILE = 901;
    private static final int IMPORT_CONFIG = 902;
    private static final int MAX_IMPORT_BYTES = 120 * 1024;

    private final ExecutorService requests = Executors.newFixedThreadPool(4);
    private final ExecutorService marketRequests = Executors.newFixedThreadPool(3);
    private final Set<Dialog> activeDialogs = new LinkedHashSet<>();
    private final Handler timer = new Handler(Looper.getMainLooper());
    private final Runnable expiry = () -> verifySession(false, () -> { });
    private LinearLayout root;
    private NativeSessionStore sessionStore;
    private NativeApi api;
    private Tab tab = Tab.MARKET;
    private volatile long generation;
    private long lastActivity;
    private boolean resumed;
    private boolean signedIn;
    private boolean loginInterrupted;
    private boolean loginPending;
    private boolean autoReloginPending;
    private boolean restoringSession;
    private boolean restoreInterrupted;
    private ServerOrigin pendingRestoreOrigin;
    private boolean needsRecheck;
    private String username;
    private JSONObject capabilities;
    private NativeMarketScreen market;
    private NativeBacktestScreen backtest;
    private NativeStrategyScreen strategy;
    private NativeAccountScreen account;
    private NativeSettingsScreen settings;
    private Tab returnTab;
    private byte[] exportBytes;
    private String exportSuccessMessage;
    private NativeApi exportSession;
    private NativeApi importSession;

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
        sessionStore = new NativeSessionStore(this);
        try {
            ServerOrigin origin = ServerOrigin.fromAddress(
                    getPreferences(MODE_PRIVATE).getString("server", ""), BuildConfig.DEBUG);
            pendingRestoreOrigin = origin;
        } catch (IllegalArgumentException invalidAddress) {
            serverForm();
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        resumed = true;
        if (pendingRestoreOrigin != null) {
            ServerOrigin target = pendingRestoreOrigin;
            pendingRestoreOrigin = null;
            restoreOrSignIn(target);
        } else if (loginInterrupted && api != null) {
            loginInterrupted = false;
            signIn(api.origin, "请重新提交登录");
        } else if (restoreInterrupted && api != null) {
            restoreInterrupted = false;
            restoreOrSignIn(api.origin);
        } else if (signedIn && needsRecheck) verifySession(true, () -> open(tab));
    }

    @Override
    protected void onPause() {
        resumed = false;
        dismissDialogs();
        timer.removeCallbacks(expiry);
        if (loginPending) loginInterrupted = true;
        if (restoringSession) restoreInterrupted = true;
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
        dismissDialogs();
        timer.removeCallbacksAndMessages(null);
        clearFileState();
        if (api != null) api.close();
        requests.shutdownNow();
        marketRequests.shutdownNow();
        super.onDestroy();
    }

    private void clearFileState() {
        exportBytes = null;
        exportSuccessMessage = null;
        exportSession = null;
        importSession = null;
    }

    private void serverForm() {
        String prefill = api == null ? "" : api.origin.toString();
        if (api != null) {
            api.close();
            api = null;
        }
        signedIn = false;
        loginPending = false;
        loginInterrupted = false;
        restoringSession = false;
        restoreInterrupted = false;
        pendingRestoreOrigin = null;
        needsRecheck = false;
        capabilities = null;
        clearFileState();
        timer.removeCallbacksAndMessages(null);
        LinearLayout form = form("连接观衡", "输入观衡服务器的访问地址");
        EditText address = field(form, "服务器地址", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setHint(BuildConfig.DEBUG ? "http://127.0.0.1:19120" : "https://gh.example.com");
        if (!prefill.isEmpty()) address.setText(prefill);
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

    private void restoreOrSignIn(ServerOrigin origin) {
        String savedToken = sessionStore.load(origin);
        if (savedToken == null || savedToken.isEmpty()) {
            signIn(origin, "");
            return;
        }
        if (api != null) api.close();
        api = new NativeApi(origin);
        api.restoreSessionCookie(savedToken);
        signedIn = false;
        loginPending = false;
        restoringSession = true;
        restoreInterrupted = false;
        needsRecheck = false;
        capabilities = null;
        clearFileState();
        timer.removeCallbacksAndMessages(null);
        LinearLayout box = form("恢复登录会话", origin.toString());
        box.addView(hint("正在与服务器核对有效会话…"));
        request(client -> client.session(false), result -> {
            restoringSession = false;
            enterSignedIn(result, false);
        }, failure -> {
            restoringSession = false;
            if (isExpired(failure)) {
                tryAutoRelogin(origin, true, null);
            } else {
                LinearLayout issue = form("无法核对登录状态", error(failure));
                issue.addView(button(this, "重试恢复", true, view -> restoreOrSignIn(origin)));
                issue.addView(button(this, "重新登录", false, view -> {
                    sessionStore.clear(origin);
                    signIn(origin, "");
                }));
                issue.addView(button(this, "更换服务器", false, view -> {
                    sessionStore.clearOriginAll(origin);
                    if (api != null) { api.close(); api = null; }
                    getPreferences(MODE_PRIVATE).edit().remove("server").apply();
                    serverForm();
                }));
            }
        });
    }

    private void enterSignedIn(JSONObject result, boolean persistCookie) {
        signedIn = true;
        onSession(result);
        if (persistCookie && api != null) {
            String token = api.sessionCookie();
            if (token != null) sessionStore.save(api.origin, token);
        }
        market = new NativeMarketScreen(this);
        backtest = new NativeBacktestScreen(this);
        strategy = new NativeStrategyScreen(this);
        account = new NativeAccountScreen(this);
        settings = new NativeSettingsScreen(this);
        returnTab = null;
        requestForSession(NativeApi::capabilities, caps -> {
            if (caps != null) {
                capabilities = caps;
                if (tab == Tab.MARKET || tab == Tab.STRATEGY || tab == Tab.ACCOUNT || tab == Tab.SETTINGS) open(tab);
            }
        }, ignored -> { });
        open(defaultTab());
    }

    private void signIn(ServerOrigin origin, String message) {
        if (api != null) api.close();
        api = new NativeApi(origin);
        signedIn = false;
        loginPending = false;
        restoringSession = false;
        restoreInterrupted = false;
        needsRecheck = false;
        capabilities = null;
        clearFileState();
        timer.removeCallbacksAndMessages(null);
        LinearLayout fields = form("登录观衡", origin.toString());
        SessionVaultCodec.Credentials savedCreds = sessionStore.loadCredentials(origin);
        EditText user = field(fields, "用户名", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        user.setAutofillHints(View.AUTOFILL_HINT_USERNAME);
        user.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_YES);
        user.setText(savedCreds != null ? savedCreds.username() : sessionStore.loadLastUsername(origin));
        EditText password = field(fields, "密码", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        password.setAutofillHints(View.AUTOFILL_HINT_PASSWORD);
        password.setImportantForAutofill(View.IMPORTANT_FOR_AUTOFILL_YES);
        if (savedCreds != null) password.setText(savedCreds.password());
        android.widget.CheckBox remember = new android.widget.CheckBox(this);
        remember.setText("记住密码（系统密钥库加密保存，过期自动续登）");
        remember.setTextColor(INK);
        remember.setChecked(sessionStore.loadRememberPassword(origin));
        fields.addView(remember);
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
            boolean shouldRemember = remember.isChecked();
            request(client -> client.login(name, credential), result -> {
                loginPending = false;
                android.view.autofill.AutofillManager afm = getSystemService(android.view.autofill.AutofillManager.class);
                if (afm != null) afm.commit();
                password.setText("");
                sessionStore.saveLoginPrefs(origin, name, shouldRemember);
                if (shouldRemember) sessionStore.saveCredentials(origin, name, credential);
                else sessionStore.clearCredentials(origin);
                enterSignedIn(result, true);
            }, failure -> {
                loginPending = false;
                view.setEnabled(true);
                status.setText(error(failure));
            });
        }));
        fields.addView(button(this, "更换服务器", false, view -> serverForm()));
    }

    private void tryAutoRelogin(ServerOrigin origin, boolean coldRestore, Runnable onRecovered) {
        sessionStore.clear(origin);
        SessionVaultCodec.Credentials creds = sessionStore.loadCredentials(origin);
        if (creds == null || autoReloginPending) {
            signIn(origin, "会话已失效，请重新登录");
            return;
        }
        autoReloginPending = true;
        if (coldRestore) {
            restoringSession = true;
            LinearLayout box = form("恢复登录会话", origin.toString());
            box.addView(hint("会话已过期，正在使用已保存凭据自动续登…"));
        }
        NativeApi fresh = new NativeApi(origin);
        requests.execute(() -> {
            try {
                JSONObject result = fresh.login(creds.username(), creds.password());
                runOnUiThread(() -> {
                    autoReloginPending = false;
                    if (isDestroyed() || (api != null && !api.origin.equals(origin))) {
                        fresh.close();
                        return;
                    }
                    NativeApi previous = api;
                    api = fresh;
                    if (previous != null && previous != fresh) previous.close();
                    String tok = fresh.sessionCookie();
                    if (tok != null) sessionStore.save(origin, tok);
                    if (coldRestore || !signedIn) {
                        restoringSession = false;
                        enterSignedIn(result, false);
                    } else {
                        onSession(result);
                        needsRecheck = false;
                        if (onRecovered != null) onRecovered.run();
                        else open(tab);
                    }
                });
            } catch (Exception failure) {
                runOnUiThread(() -> {
                    fresh.close();
                    autoReloginPending = false;
                    if (isDestroyed() || (api != null && !api.origin.equals(origin))) return;
                    restoringSession = false;
                    if (failure instanceof NativeApi.ResponseError resp
                            && (resp.status == 401 || resp.status == 403 || resp.status == 429)) {
                        sessionStore.clearCredentials(origin);
                        signIn(origin, "已保存的登录凭据已失效，请重新登录");
                    } else {
                        LinearLayout issue = form("无法恢复登录会话", error(failure));
                        issue.addView(button(this, "重试", true, view -> restoreOrSignIn(origin)));
                        issue.addView(button(this, "手动登录", false, view -> signIn(origin, "")));
                    }
                });
            }
        });
    }

    private void onSession(JSONObject data) {
        username = data.optString("username");
        timer.removeCallbacks(expiry);
        long rawMs = (long) (Math.min(data.optDouble("expires_in_seconds", 30), 6 * 3600) * 1000) + 1000L;
        long delay = Math.max(500L, rawMs);
        if (resumed) timer.postDelayed(expiry, delay);
    }

    private void verifySession(boolean foreground, Runnable success) {
        if (!signedIn || !resumed) return;
        request(client -> client.session(false), data -> {
            onSession(data);
            needsRecheck = false;
            success.run();
        }, failure -> {
            if (isExpired(failure)) {
                ServerOrigin target = api == null ? null : api.origin;
                if (target != null) tryAutoRelogin(target, false, success);
                else serverForm();
            } else {
                if (!foreground) {
                    generation++;
                    needsRecheck = true;
                }
                LinearLayout issue = form("无法核对登录状态", error(failure));
                issue.addView(button(this, "重试", true, view -> verifySession(true, () -> open(tab))));
                issue.addView(button(this, "重新登录", false, view -> {
                    ServerOrigin target = api == null ? null : api.origin;
                    if (target != null) {
                        sessionStore.clear(target);
                        signIn(target, "");
                    } else {
                        serverForm();
                    }
                }));
                issue.addView(button(this, "更换服务器", false, view -> {
                    ServerOrigin target = api == null ? null : api.origin;
                    if (target != null) sessionStore.clearOriginAll(target);
                    getPreferences(MODE_PRIVATE).edit().remove("server").apply();
                    serverForm();
                }));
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
        showDialog(new AlertDialog.Builder(this).setTitle("切换服务器")
                .setMessage("切换前会清除当前 App 会话、已保存的登录令牌、页面状态及未完成的导出，行情和策略查询将按新服务器重新读取。")
                .setNegativeButton(android.R.string.cancel, null)
                .setPositiveButton("继续", (dialog, which) -> {
                    if (api != null) {
                        sessionStore.clearOriginAll(api.origin);
                        api.close();
                    }
                    api = null;
                    signedIn = false;
                    capabilities = null;
                    market = null;
                    strategy = null;
                    backtest = null;
                    account = null;
                    settings = null;
                    returnTab = null;
                    clearFileState();
                    timer.removeCallbacksAndMessages(null);
                    getPreferences(MODE_PRIVATE).edit().remove("server").apply();
                    serverForm();
                }));
    }

    void logout() {
        ServerOrigin currentOrigin = api == null ? null : api.origin;
        if (currentOrigin != null) {
            sessionStore.clear(currentOrigin);
            sessionStore.clearCredentials(currentOrigin);
            sessionStore.saveLoginPrefs(currentOrigin, username(), false);
        }
        requestForSession(client -> client.write("POST", "/v1/auth/logout", new JSONObject()),
                result -> { if (currentOrigin != null) signIn(currentOrigin, "已退出当前设备"); else serverForm(); },
                failure -> { if (currentOrigin != null) signIn(currentOrigin, "已清除本机会话。服务端未确认退出。"); else serverForm(); });
    }

    void logoutAll() {
        ServerOrigin currentOrigin = api == null ? null : api.origin;
        if (currentOrigin != null) {
            sessionStore.clear(currentOrigin);
            sessionStore.clearCredentials(currentOrigin);
            sessionStore.saveLoginPrefs(currentOrigin, username(), false);
        }
        requestForSession(client -> client.write("POST", "/v1/auth/logout-all", new JSONObject()),
                result -> { if (currentOrigin != null) signIn(currentOrigin, "已退出全部设备，请重新登录"); else serverForm(); },
                failure -> { if (currentOrigin != null) signIn(currentOrigin, "已清除本机会话。服务端未确认全部退出：" + error(failure)); else serverForm(); });
    }

    void changePassword(String currentPassword, String newPassword, Consumer<String> onError) {
        ServerOrigin currentOrigin = api == null ? null : api.origin;
        requestForSession(client -> client.write("POST", "/v1/auth/password",
                        NativeApi.object("current_password", currentPassword, "new_password", newPassword)),
                result -> {
                    if (currentOrigin != null) {
                        sessionStore.clear(currentOrigin);
                        sessionStore.clearCredentials(currentOrigin);
                        signIn(currentOrigin, "密码已修改，全部设备需重新登录");
                    } else {
                        serverForm();
                    }
                },
                failure -> onError.accept(error(failure)));
    }

    String username() { return username == null ? "" : username; }
    ServerOrigin origin() { return api.origin; }
    boolean managementAvailable() { return api != null && api.managementAvailable(); }
    JSONObject capabilities() { return capabilities == null ? new JSONObject() : capabilities; }
    long currentGeneration() { return generation; }

    void scheduleForScreen(long issuedGeneration, long delayMs, Runnable task) {
        NativeApi current = api;
        timer.postDelayed(() -> {
            if (api == current && !isDestroyed() && resumed && signedIn && generation == issuedGeneration) {
                task.run();
            }
        }, delayMs);
    }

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

    void openStrategyLaunch(JSONObject draft) {
        if (strategy == null) return;
        strategy.openLaunch(draft);
        touchSession();
        open(Tab.STRATEGY);
    }

    void openMarket(NativeMarketData.Security security) {
        openMarket(security, Tab.ACCOUNT);
    }

    void openMarket(NativeMarketData.Security security, Tab fromTab) {
        returnTab = fromTab;
        market.select(security);
    }

    boolean returnFromMarket() {
        if (returnTab == null) return false;
        Tab target = returnTab;
        returnTab = null;
        open(target);
        return true;
    }

    void openAccountOrders(String orderStatusFilter, String runIdFilter) {
        if (account == null) return;
        account.openOrdersFiltered(orderStatusFilter, runIdFilter);
        touchSession();
        open(Tab.ACCOUNT);
    }

    void saveConfig(String json) {
        saveBytes(json.getBytes(StandardCharsets.UTF_8), "application/json", "guanheng.json", "配置文件已保存");
    }

    @SuppressWarnings("deprecation")
    void saveBytes(byte[] bytes, String mimeType, String filename, String successMessage) {
        exportBytes = bytes;
        exportSuccessMessage = successMessage;
        exportSession = api;
        Intent save = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType(mimeType == null || mimeType.isBlank() ? "application/octet-stream" : mimeType)
                .putExtra(Intent.EXTRA_TITLE, filename);
        try { startActivityForResult(save, EXPORT_FILE); }
        catch (android.content.ActivityNotFoundException missingPicker) {
            exportBytes = null;
            exportSuccessMessage = null;
            exportSession = null;
            Toast.makeText(this, "此设备无法选择保存位置", Toast.LENGTH_LONG).show();
        }
    }

    @SuppressWarnings("deprecation")
    void pickJsonFile() {
        importSession = api;
        Intent pick = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType("*/*")
                .putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"application/json", "text/plain"});
        try { startActivityForResult(pick, IMPORT_CONFIG); }
        catch (android.content.ActivityNotFoundException missingPicker) {
            importSession = null;
            Toast.makeText(this, "此设备无法打开文件选择器", Toast.LENGTH_LONG).show();
        }
    }

    @Override @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == EXPORT_FILE) {
            byte[] payload = exportBytes;
            String okMessage = exportSuccessMessage == null ? "文件已保存" : exportSuccessMessage;
            boolean sameSession = signedIn && exportSession == api;
            exportBytes = null;
            exportSuccessMessage = null;
            exportSession = null;
            if (!sameSession || payload == null || resultCode != RESULT_OK || data == null || data.getData() == null) return;
            android.net.Uri target = data.getData();
            requests.execute(() -> {
                String message = okMessage;
                try (OutputStream file = getContentResolver().openOutputStream(target, "wt")) {
                    if (file == null) throw new IOException();
                    file.write(payload);
                } catch (IOException | SecurityException failure) { message = "文件保存失败，请重新选择位置"; }
                String result = message;
                runOnUiThread(() -> {
                    if (!isDestroyed()) Toast.makeText(this, result, Toast.LENGTH_LONG).show();
                });
            });
        } else if (requestCode == IMPORT_CONFIG) {
            NativeApi sessionAtPick = importSession;
            importSession = null;
            boolean sameSession = signedIn && sessionAtPick == api;
            if (!sameSession || resultCode != RESULT_OK || data == null || data.getData() == null) return;
            android.net.Uri source = data.getData();
            requests.execute(() -> {
                String text = null;
                String err = null;
                try (InputStream stream = getContentResolver().openInputStream(source)) {
                    if (stream == null) throw new IOException("无法读取所选文件");
                    ByteArrayOutputStream out = new ByteArrayOutputStream();
                    byte[] buf = new byte[4096];
                    for (int n; (n = stream.read(buf)) != -1; ) {
                        if (out.size() + n > MAX_IMPORT_BYTES) {
                            throw new IOException("配置文件超出 120 KiB 大小限制（服务端请求体上限 128 KiB）");
                        }
                        out.write(buf, 0, n);
                    }
                    text = out.toString(StandardCharsets.UTF_8.name());
                } catch (IOException | SecurityException failure) {
                    err = failure.getMessage() == null ? "读取配置文件失败" : failure.getMessage();
                }
                String finalText = text;
                String finalErr = err;
                runOnUiThread(() -> {
                    if (!isDestroyed() && signedIn && api == sessionAtPick && settings != null) {
                        settings.onConfigFilePicked(finalText, finalErr);
                        if (tab == Tab.SETTINGS && resumed && !needsRecheck) open(Tab.SETTINGS);
                    }
                });
            });
        }
    }

    @Override
    public boolean dispatchTouchEvent(android.view.MotionEvent ev) {
        if (signedIn && resumed && ev != null && ev.getActionMasked() == android.view.MotionEvent.ACTION_DOWN) {
            touchSession();
        }
        return super.dispatchTouchEvent(ev);
    }

    void touchSession() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastActivity < 60_000 && lastActivity != 0) return;
        lastActivity = now;
        NativeApi client = api;
        if (client == null) return;
        requests.execute(() -> {
            try {
                JSONObject state = client.session(true);
                runOnUiThread(() -> { if (api == client && resumed && signedIn) onSession(state); });
            } catch (Exception failure) {
                if (isExpired(failure)) runOnUiThread(() -> { if (api == client && resumed && signedIn) expired(); });
            }
        });
    }

    AlertDialog showDialog(AlertDialog.Builder builder) {
        if (isFinishing() || isDestroyed()) return null;
        AlertDialog dialog = builder.create();
        trackDialog(dialog);
        dialog.show();
        return dialog;
    }

    void trackDialog(Dialog dialog) {
        if (dialog == null) return;
        activeDialogs.add(dialog);
        dialog.setOnDismissListener(d -> activeDialogs.remove(dialog));
    }

    void dismissDialogs() {
        List<Dialog> copy = new ArrayList<>(activeDialogs);
        activeDialogs.clear();
        for (Dialog dialog : copy) {
            try {
                if (dialog.isShowing()) dialog.dismiss();
            } catch (IllegalArgumentException ignored) { }
        }
    }

    <T> void request(Work<T> action, Consumer<T> success, Consumer<Exception> failed) {
        requestOn(requests, action, success, failed, true);
    }

    <T> void requestMarket(Work<T> action, Consumer<T> success, Consumer<Exception> failed) {
        requestOn(marketRequests, action, success, failed, true);
    }

    <T> void requestForSession(Work<T> action, Consumer<T> success, Consumer<Exception> failed) {
        requestOn(requests, action, success, failed, false);
    }

    void refreshBacktest() {
        if (tab == Tab.BACKTEST && resumed && signedIn) open(Tab.BACKTEST);
    }

    void refreshStrategy() {
        if (tab == Tab.STRATEGY && resumed && signedIn) open(Tab.STRATEGY);
    }

    void refreshSettings() {
        if (tab == Tab.SETTINGS && resumed && signedIn) open(Tab.SETTINGS);
    }

    private <T> void requestOn(ExecutorService executor, Work<T> action, Consumer<T> success,
                               Consumer<Exception> failed, boolean screenBound) {
        NativeApi current = api;
        if (current == null) return;
        long issued = generation;
        executor.execute(() -> {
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
        dismissDialogs();
        ServerOrigin target = api == null ? null : api.origin;
        if (target != null) {
            tryAutoRelogin(target, false, () -> open(tab));
        } else {
            serverForm();
        }
    }

    static String error(Exception failure) {
        if (failure instanceof java.net.SocketTimeoutException) return "请求超时，请稍后重试";
        if (failure instanceof java.net.ConnectException) return "无法连接观衡服务器";
        if (failure instanceof javax.net.ssl.SSLException) return "服务器证书或 HTTPS 连接无效";
        if (failure instanceof org.json.JSONException || failure instanceof ClassCastException) return "服务器响应格式无效";
        return failure.getMessage() == null ? "操作暂时不可用" : failure.getMessage();
    }

    private LinearLayout form(String title, String description) {
        dismissDialogs();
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
        edit.setSingleLine();
        edit.setInputType(inputType);
        int cls = inputType & InputType.TYPE_MASK_CLASS;
        int var = inputType & InputType.TYPE_MASK_VARIATION;
        if ((cls == InputType.TYPE_CLASS_TEXT
                && (var == InputType.TYPE_TEXT_VARIATION_PASSWORD
                    || var == InputType.TYPE_TEXT_VARIATION_WEB_PASSWORD))
                || (cls == InputType.TYPE_CLASS_NUMBER
                    && var == InputType.TYPE_NUMBER_VARIATION_PASSWORD)) {
            edit.setTransformationMethod(PasswordTransformationMethod.getInstance());
        }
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
