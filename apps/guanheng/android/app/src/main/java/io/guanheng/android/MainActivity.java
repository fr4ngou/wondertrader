package io.guanheng.android;

import android.app.Activity;
import android.annotation.SuppressLint;
import android.app.AlertDialog;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.net.Uri;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.view.inputmethod.EditorInfo;
import android.view.inputmethod.InputMethodManager;
import android.webkit.CookieManager;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.ServiceWorkerController;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebStorage;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.PopupMenu;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import android.window.OnBackInvokedDispatcher;

import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.concurrent.ExecutorService;

public final class MainActivity extends Activity {
    private static final int PICK_FILE = 1;
    private static final int SAVE_EXPORT = 2;
    private static final String SERVER = "server";
    private final ExecutorService files = Executors.newSingleThreadExecutor();
    private LinearLayout root;
    private FrameLayout body;
    private WebView web;
    private TextView cover;
    private ServerOrigin origin;
    private ValueCallback<Uri[]> fileChoice;
    private ExportFile export;
    private boolean saving;
    private boolean trusted;
    private boolean paused;
    private boolean editing;
    private boolean clearing;
    private boolean failed;

    @Override
    public void onCreate(Bundle state) {
        super.onCreate(state);
        root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(243, 247, 246));
        if (Build.VERSION.SDK_INT >= 35) {
            root.setOnApplyWindowInsetsListener((view, insets) -> {
                Insets visible = insets.getInsets(WindowInsets.Type.systemBars()
                        | WindowInsets.Type.displayCutout() | WindowInsets.Type.ime());
                view.setPadding(visible.left, visible.top, visible.right, visible.bottom);
                return WindowInsets.CONSUMED;
            });
        }
        setContentView(root);
        if (Build.VERSION.SDK_INT >= 33) {
            setRecentsScreenshotEnabled(false);
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG);
        ServiceWorkerController.getInstance().getServiceWorkerWebSettings().setBlockNetworkLoads(true);
        try {
            origin = ServerOrigin.fromAddress(getPreferences(MODE_PRIVATE).getString(SERVER, ""), BuildConfig.DEBUG);
            showBrowser();
        } catch (IllegalArgumentException invalidSavedAddress) {
            showAddress();
        }
    }

    private int size(int dp) {
        return Math.round(dp * getResources().getDisplayMetrics().density);
    }

    private TextView text(int label, int size, boolean bold) {
        TextView view = new TextView(this);
        view.setText(label);
        view.setTextSize(size);
        view.setTextColor(Color.rgb(24, 43, 42));
        if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        return view;
    }

    private Button button(int label, View.OnClickListener action) {
        Button button = new Button(this);
        button.setText(label);
        button.setAllCaps(false);
        button.setMinHeight(size(48));
        button.setOnClickListener(action);
        return button;
    }

    private void showAddress() {
        editing = true;
        if (web != null) web.onPause();
        root.removeAllViews();
        ScrollView scroll = new ScrollView(this);
        LinearLayout form = new LinearLayout(this);
        form.setOrientation(LinearLayout.VERTICAL);
        form.setPadding(size(24), size(28), size(24), size(16));
        scroll.addView(form);
        root.addView(scroll);

        form.addView(text(R.string.connect_title, 26, true));
        TextView explanation = text(R.string.connect_message, 15, false);
        explanation.setPadding(0, size(8), 0, size(18));
        form.addView(explanation);
        EditText address = new EditText(this);
        address.setSingleLine();
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setImeOptions(EditorInfo.IME_ACTION_GO);
        address.setContentDescription(getString(R.string.server_address));
        address.setHint(R.string.server_placeholder);
        if (origin != null) address.setText(origin.toString());
        form.addView(address, -1, -2);
        View.OnClickListener connect = ignored -> {
            try {
                ServerOrigin next = ServerOrigin.fromAddress(address.getText().toString(), BuildConfig.DEBUG);
                if (origin != null && !origin.toString().equals(next.toString())) {
                    new AlertDialog.Builder(this).setTitle(R.string.switch_title).setMessage(R.string.switch_message)
                            .setNegativeButton(android.R.string.cancel, null)
                            .setPositiveButton(R.string.switch_server, (dialog, which) -> connectTo(next)).show();
                } else {
                    connectTo(next);
                }
            } catch (IllegalArgumentException error) {
                address.setError(getString(R.string.invalid_address));
            }
        };
        address.setOnEditorActionListener((field, action, event) -> {
            if (action != EditorInfo.IME_ACTION_GO) return false;
            connect.onClick(field);
            return true;
        });
        form.addView(button(R.string.connect, connect));
        if (origin != null) form.addView(button(android.R.string.cancel, ignored -> showBrowser()));
        if (BuildConfig.DEBUG) form.addView(text(R.string.connect_debug, 13, false));
    }

    @SuppressLint("ApplySharedPref") // Clear the old address on disk before destroying its WebView.
    private void connectTo(ServerOrigin next) {
        if (clearing) return;
        getSystemService(InputMethodManager.class).hideSoftInputFromWindow(root.getWindowToken(), 0);
        if (origin != null && origin.toString().equals(next.toString())) {
            showBrowser();
            return;
        }
        // Remove the persisted address before clearing, so an interrupted switch cannot restore the old page.
        if (!getPreferences(MODE_PRIVATE).edit().remove(SERVER).commit()) {
            toast(R.string.save_address_failed);
            return;
        }
        clearing = true;
        if (web != null) {
            web.clearCache(true);
            web.clearHistory();
        }
        destroyBrowser();
        WebStorage.getInstance().deleteAllData();
        CookieManager manager = CookieManager.getInstance();
        manager.removeAllCookies(ignored -> {
            manager.flush();
            if (isFinishing() || isDestroyed()) return;
            origin = next;
            getPreferences(MODE_PRIVATE).edit().putString(SERVER, origin.toString()).apply();
            clearing = false;
            showBrowser();
        });
    }

    @SuppressLint("SetJavaScriptEnabled") // The pinned Guanheng origin serves a React application.
    private void showBrowser() {
        editing = false;
        if (web != null) {
            root.removeAllViews();
            root.addView(toolbar());
            root.addView(body, new LinearLayout.LayoutParams(-1, 0, 1));
            web.onResume();
            showCurrentPage();
            return;
        }
        root.removeAllViews();
        root.addView(toolbar());
        body = new FrameLayout(this);
        root.addView(body, new LinearLayout.LayoutParams(-1, 0, 1));
        web = new WebView(this);
        body.addView(web, new FrameLayout.LayoutParams(-1, -1));
        cover = text(R.string.loading, 16, false);
        cover.setGravity(Gravity.CENTER);
        cover.setPadding(size(20), size(12), size(20), size(12));
        cover.setBackgroundColor(Color.rgb(243, 247, 246));
        cover.setOnClickListener(view -> { if (failed) loadHome(); });
        body.addView(cover, new FrameLayout.LayoutParams(-1, -1));
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setSupportMultipleWindows(false);
        settings.setJavaScriptCanOpenWindowsAutomatically(false);
        settings.setUserAgentString(settings.getUserAgentString() + " GuanhengAndroid/1");
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);
        web.setWebViewClient(browserClient(origin));
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
                if (!trusts(view) || params.isCaptureEnabled() || fileChoice != null) {
                    callback.onReceiveValue(null);
                    return true;
                }
                Intent picker = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                        .setType("application/json");
                fileChoice = callback;
                try {
                    startActivityForResult(picker, PICK_FILE);
                } catch (ActivityNotFoundException missing) {
                    cancelFileChoice();
                    toast(R.string.file_unavailable);
                }
                return true;
            }
        });
        web.setDownloadListener((url, agent, disposition, mime, length) -> chooseExport(url));
        loadHome();
    }

    private LinearLayout toolbar() {
        LinearLayout bar = new LinearLayout(this);
        bar.setGravity(Gravity.CENTER_VERTICAL);
        bar.setPadding(size(16), 0, size(8), 0);
        bar.addView(text(R.string.app_name, 18, true), new LinearLayout.LayoutParams(0, size(48), 1));
        TextView name = (TextView) bar.getChildAt(0);
        name.setGravity(Gravity.CENTER_VERTICAL);
        bar.addView(button(R.string.server_menu, anchor -> {
            PopupMenu menu = new PopupMenu(this, anchor);
            menu.getMenu().add(0, 1, 0, R.string.open_home);
            menu.getMenu().add(0, 2, 1, R.string.reload);
            menu.getMenu().add(0, 3, 2, R.string.switch_server).setEnabled(!saving && export == null);
            menu.setOnMenuItemClickListener(item -> {
                switch (item.getItemId()) {
                    case 1 -> loadHome();
                    case 2 -> { if (failed) loadHome(); else web.reload(); }
                    case 3 -> showAddress();
                    default -> { return false; }
                }
                return true;
            });
            menu.show();
        }));
        return bar;
    }

    private WebViewClient browserClient(ServerOrigin pinned) {
        return new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String target = request.getUrl().toString();
                if (pinned.contains(target)) {
                    if (request.isForMainFrame() && request.getMethod().equals("GET")
                            && ExportFile.forUrl(pinned, target) != null) {
                        chooseExport(target);
                        return true;
                    }
                    return false;
                }
                if (request.isForMainFrame() && trusts(view)) {
                    if (request.hasGesture() && !request.isRedirect() && ServerOrigin.externalHttps(target)) {
                        try {
                            startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(target)));
                            return true;
                        } catch (ActivityNotFoundException ignored) { }
                    }
                    toast(R.string.navigation_blocked);
                }
                return true;
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                if (pinned.contains(request.getUrl().toString())) return null;
                return new WebResourceResponse("text/plain", "UTF-8", 403, "Blocked",
                        Map.of(), new ByteArrayInputStream(new byte[0]));
            }

            @Override
            public void onPageStarted(WebView view, String url, android.graphics.Bitmap icon) {
                if (view != web) return;
                trusted = false;
                if (!pinned.contains(url)) showFailure(R.string.navigation_blocked);
                else {
                    failed = false;
                    cover.setText(R.string.loading);
                    cover.setVisibility(View.VISIBLE);
                }
            }

            @Override
            public void onPageCommitVisible(WebView view, String url) {
                if (view != web || failed) return;
                if (pinned.contains(url)) {
                    trusted = true;
                    showCurrentPage();
                } else {
                    showFailure(R.string.navigation_blocked);
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (view == web && request.isForMainFrame() && !failed) showFailure(R.string.connection_failed);
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                handler.cancel();
                if (view == web) showFailure(R.string.certificate_error);
            }

            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
                if (view != web) return true;
                destroyBrowser();
                if (!editing && !paused) showBrowser();
                return true;
            }
        };
    }

    private boolean trusts(WebView view) {
        return trusted && !editing && view != null && view == web && origin != null && origin.contains(view.getUrl());
    }

    private void showCurrentPage() {
        WebView current = web;
        if (!paused && trusts(current) && !failed) {
            current.evaluateJavascript("window.dispatchEvent(new Event('guanheng-native-resume'))", ignored -> {
                if (trusts(current) && !paused && !failed) cover.setVisibility(View.GONE);
            });
        }
    }

    private void showFailure(int error) {
        failed = true;
        trusted = false;
        web.stopLoading();
        cover.setText(error);
        cover.setVisibility(View.VISIBLE);
    }

    private void loadHome() {
        trusted = false;
        failed = false;
        cover.setText(R.string.loading);
        cover.setVisibility(View.VISIBLE);
        web.loadUrl(origin + "/");
    }

    private void chooseExport(String url) {
        ExportFile file = trusts(web) ? ExportFile.forUrl(origin, url) : null;
        if (file == null || saving || export != null) {
            toast(R.string.download_unavailable);
            return;
        }
        Intent target = new Intent(Intent.ACTION_CREATE_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType(file.mime()).putExtra(Intent.EXTRA_TITLE, getString(file.filename()));
        export = file;
        try {
            startActivityForResult(target, SAVE_EXPORT);
        } catch (ActivityNotFoundException missing) {
            export = null;
            toast(R.string.file_unavailable);
        }
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        Uri uri = result == RESULT_OK && data != null ? data.getData() : null;
        boolean chosen = uri != null && "content".equals(uri.getScheme());
        if (request == PICK_FILE && fileChoice != null) {
            ValueCallback<Uri[]> callback = fileChoice;
            fileChoice = null;
            callback.onReceiveValue(chosen && trusts(web) ? new Uri[]{uri} : null);
        }
        if (request == SAVE_EXPORT) {
            ExportFile file = export;
            export = null;
            if (!chosen || file == null || !trusts(web) || !origin.contains(file.url())) return;
            saving = true;
            toast(R.string.download_running);
            String cookie = file.currentCookie();
            files.execute(() -> {
                int message = R.string.download_done;
                try {
                    file.save(getCacheDir(), getContentResolver(), uri, cookie);
                } catch (IOException | SecurityException failure) {
                    message = R.string.download_failed;
                }
                int completed = message;
                runOnUiThread(() -> {
                    saving = false;
                    if (!isDestroyed()) toast(completed);
                });
            });
        }
    }

    private void cancelFileChoice() {
        if (fileChoice == null) return;
        fileChoice.onReceiveValue(null);
        fileChoice = null;
    }

    private void toast(int message) {
        Toast.makeText(this, message, Toast.LENGTH_SHORT).show();
    }

    @Override
    protected void onResume() {
        super.onResume();
        paused = false;
        if (!editing && origin != null) {
            if (web == null) showBrowser();
            else {
                web.onResume();
                showCurrentPage();
            }
        }
    }

    @Override
    protected void onPause() {
        paused = true;
        if (web != null) {
            web.onPause();
            if (!failed) {
                cover.setText(R.string.loading);
                cover.setVisibility(View.VISIBLE);
            }
        }
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    @SuppressLint("GestureBackNavigation") // API 33+ uses the registered platform dispatcher.
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        goBack();
    }

    private void goBack() {
        if (clearing) return;
        if (editing && origin != null) showBrowser();
        else if (web != null && web.canGoBack()) web.goBack();
        else finish();
    }

    private void destroyBrowser() {
        cancelFileChoice();
        trusted = false;
        if (web == null) return;
        body.removeView(web);
        web.destroy();
        web = null;
    }

    @Override
    protected void onDestroy() {
        destroyBrowser();
        files.shutdown();
        super.onDestroy();
    }
}
