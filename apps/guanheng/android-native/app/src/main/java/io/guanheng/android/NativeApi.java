package io.guanheng.android;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;
import org.json.JSONTokener;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.CookieManager;
import java.net.CookiePolicy;
import java.net.HttpCookie;
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;

/** One origin and one in-memory HTTP cookie jar. The Android app uses the Web API unchanged. */
final class NativeApi {
    record BinaryResponse(byte[] bytes, String contentType, String filename) { }

    final ServerOrigin origin;
    private final CookieManager cookies = new CookieManager(null, CookiePolicy.ACCEPT_ORIGINAL_SERVER);
    private String csrf;
    private boolean closed;
    private volatile boolean managementAvailable = true;
    private volatile JSONObject cachedCapabilities;

    NativeApi(ServerOrigin origin) {
        this.origin = origin;
    }

    synchronized void close() {
        closed = true;
        csrf = null;
        cachedCapabilities = null;
        cookies.getCookieStore().removeAll();
    }

    /** Returns the server-issued opaque session cookie value for Keystore persistence (never a password). */
    synchronized String sessionCookie() {
        if (closed) return null;
        URI target = URI.create(origin.toString() + "/");
        for (HttpCookie cookie : cookies.getCookieStore().get(target)) {
            if ("guanheng_user".equals(cookie.getName())) {
                String value = cookie.getValue();
                if (SessionVaultCodec.isValidToken(value)) return value;
            }
        }
        return null;
    }

    /** Restores a previously Keystore-decrypted session cookie into this origin's in-memory cookie jar. */
    synchronized void restoreSessionCookie(String token) {
        if (closed || !SessionVaultCodec.isValidToken(token)) return;
        URI base = URI.create(origin.toString() + "/");
        HttpCookie cookie = new HttpCookie("guanheng_user", token);
        cookie.setPath("/");
        cookie.setDomain(base.getHost());
        cookie.setHttpOnly(true);
        cookie.setSecure("https".equals(base.getScheme()));
        cookie.setVersion(0);
        cookies.getCookieStore().add(base, cookie);
    }

    boolean managementAvailable() { return managementAvailable; }
    JSONObject cachedCapabilities() { return cachedCapabilities; }
    void invalidateCapabilities() { cachedCapabilities = null; }

    JSONObject login(String username, String password) throws IOException, JSONException {
        JSONObject challenge = get("/v1/auth/challenge");
        if (!challenge.optBoolean("configured")) throw new IOException("请先在服务端设置观衡账号");
        JSONObject result = (JSONObject) request("POST", "/v1/auth/login",
                object("username", username, "password", password), challenge.getString("csrf"));
        return acceptSession(result);
    }

    JSONObject session(boolean activity) throws IOException, JSONException {
        JSONObject result = activity ? write("POST", "/v1/auth/activity", new JSONObject()) : get("/v1/auth/session");
        return acceptSession(result);
    }

    JSONObject capabilities() {
        JSONObject cached = cachedCapabilities;
        if (cached != null) return cached;
        try {
            JSONObject data = get("/v1/ui/capabilities");
            cachedCapabilities = data;
            return data;
        } catch (Exception ignored) {
            return null;
        }
    }

    private synchronized JSONObject acceptSession(JSONObject data) throws IOException, JSONException {
        if (closed) throw new IOException("会话已关闭");
        csrf = data.getString("csrf");
        if (data.has("management_available")) {
            managementAvailable = data.optBoolean("management_available", true);
        }
        return data;
    }

    JSONObject get(String path) throws IOException, JSONException {
        return (JSONObject) request("GET", path, null, null);
    }

    JSONArray array(String path) throws IOException, JSONException {
        return (JSONArray) request("GET", path, null, null);
    }

    JSONObject delete(String path) throws IOException, JSONException {
        return write("DELETE", path, null);
    }

    /** Admin non-GET routes strictly require Content-Type: application/json and a non-empty JSON object. */
    JSONObject postAdmin(String path, JSONObject data) throws IOException, JSONException {
        return write("POST", path, data == null ? new JSONObject() : data);
    }

    JSONObject write(String method, String path, JSONObject data) throws IOException, JSONException {
        String proof;
        synchronized (this) {
            if (csrf == null) throw new ResponseError(401, "请重新登录观衡");
            proof = csrf;
        }
        return (JSONObject) request(method, path, data, proof);
    }

    BinaryResponse downloadBytes(String path, String accept, int maxBytes, String fallbackFilename)
            throws IOException {
        HttpURLConnection connection = open(path, "GET", accept, null);
        try {
            int status = connection.getResponseCode();
            if (status >= 300 && status < 400) throw new IOException("服务器返回重定向，请检查访问地址");
            recordCookies(connection);
            InputStream stream = status < 300 ? connection.getInputStream() : connection.getErrorStream();
            try (stream) {
                if (status >= 400) throw parseError(status, stream);
                if (stream == null) throw new IOException("服务器未返回文件内容");
                byte[] bytes = readBytes(stream, maxBytes);
                String contentType = connection.getContentType();
                String disposition = connection.getHeaderField("Content-Disposition");
                String filename = ParityLogic.safeFilename(disposition, fallbackFilename);
                return new BinaryResponse(bytes, contentType == null ? "application/octet-stream" : contentType, filename);
            }
        } finally {
            connection.disconnect();
        }
    }

    private Object request(String method, String path, JSONObject data, String proof)
            throws IOException, JSONException {
        URI url = validatePath(path);
        HttpURLConnection connection = open(path, method, "application/json", proof);
        try {
            if (data != null) {
                byte[] body = data.toString().getBytes(StandardCharsets.UTF_8);
                connection.setDoOutput(true);
                connection.setFixedLengthStreamingMode(body.length);
                connection.setRequestProperty("Content-Type", "application/json");
                try (OutputStream stream = connection.getOutputStream()) {
                    stream.write(body);
                }
            }
            int status = connection.getResponseCode();
            if (status >= 300 && status < 400) throw new IOException("服务器返回重定向，请检查访问地址");
            synchronized (this) {
                if (closed) throw new IOException("会话已关闭");
                cookies.put(url, connection.getHeaderFields());
            }
            InputStream stream = status < 300 ? connection.getInputStream() : connection.getErrorStream();
            try (stream) {
                if (status >= 400) throw parseError(status, stream);
                return new JSONTokener(readText(stream, 8 * 1024 * 1024)).nextValue();
            }
        } finally {
            connection.disconnect();
        }
    }

    private URI validatePath(String path) throws IOException {
        if (!ParityLogic.isSafeApiPath(path)) {
            throw new IOException("请求路径不受支持");
        }
        URI url = URI.create(origin + path);
        if (!origin.contains(url.toString()) || url.getRawFragment() != null) {
            throw new IOException("请求地址与当前服务器不一致");
        }
        return url;
    }

    private HttpURLConnection open(String path, String method, String accept, String proof) throws IOException {
        URI url = validatePath(path);
        URL endpoint = url.toURL();
        // Respect Android's proxy for HTTPS. The debug-only loopback server stays local.
        HttpURLConnection connection = (HttpURLConnection) ("https".equals(url.getScheme())
                ? endpoint.openConnection()
                : endpoint.openConnection(Proxy.NO_PROXY));
        connection.setInstanceFollowRedirects(false);
        connection.setUseCaches(false);
        connection.setConnectTimeout(6000);
        connection.setReadTimeout(30000);
        connection.setRequestMethod(method);
        connection.setRequestProperty("Accept", accept);
        synchronized (this) {
            if (closed) throw new IOException("会话已关闭");
            for (Map.Entry<String, List<String>> header : cookies.get(url, Map.of()).entrySet()) {
                connection.setRequestProperty(header.getKey(), String.join("; ", header.getValue()));
            }
        }
        if (proof != null) {
            connection.setRequestProperty("Origin", origin.toString());
            connection.setRequestProperty("X-Guanheng-CSRF", proof);
        }
        return connection;
    }

    private void recordCookies(HttpURLConnection connection) throws IOException {
        synchronized (this) {
            if (closed) throw new IOException("会话已关闭");
            try {
                cookies.put(connection.getURL().toURI(), connection.getHeaderFields());
            } catch (java.net.URISyntaxException ignored) { }
        }
    }

    private static ResponseError parseError(int status, InputStream stream) throws IOException {
        String detail = "服务器返回 " + status;
        String code = "";
        if (stream != null) {
            try {
                JSONObject error = new JSONObject(readText(stream, 64 * 1024));
                Object description = error.opt("detail");
                if (description instanceof JSONObject item) {
                    code = item.optString("code");
                    description = item.opt("message");
                } else if (description instanceof JSONArray items && items.length() > 0) {
                    JSONObject first = items.optJSONObject(0);
                    if (first != null) description = first.optString("msg", detail);
                }
                if (description instanceof String message && !message.isBlank() && message.length() <= 500) {
                    detail = message;
                }
            } catch (JSONException ignored) { }
        }
        return new ResponseError(status, code, detail);
    }

    private static byte[] readBytes(InputStream stream, int limit) throws IOException {
        ByteArrayOutputStream result = new ByteArrayOutputStream();
        byte[] bytes = new byte[8192];
        for (int count; (count = stream.read(bytes)) != -1; ) {
            if (result.size() + count > limit) throw new IOException("服务器响应超出读取范围");
            result.write(bytes, 0, count);
        }
        return result.toByteArray();
    }

    private static String readText(InputStream stream, int limit) throws IOException {
        if (stream == null) return "{}";
        return new String(readBytes(stream, limit), StandardCharsets.UTF_8);
    }

    static JSONObject object(Object... fields) throws JSONException {
        JSONObject body = new JSONObject();
        for (int i = 0; i < fields.length; i += 2) body.put((String) fields[i], fields[i + 1]);
        return body;
    }

    static final class ResponseError extends IOException {
        final int status;
        final String code;

        ResponseError(int status, String message) {
            this(status, "", message);
        }

        ResponseError(int status, String code, String message) {
            super(message);
            this.status = status;
            this.code = code;
        }
    }
}
