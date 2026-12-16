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
import java.net.HttpURLConnection;
import java.net.Proxy;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;

/** One origin and one in-memory HTTP cookie jar. The Android app uses the Web API unchanged. */
final class NativeApi {
    final ServerOrigin origin;
    private final CookieManager cookies = new CookieManager(null, CookiePolicy.ACCEPT_ORIGINAL_SERVER);
    private String csrf;
    private boolean closed;

    NativeApi(ServerOrigin origin) {
        this.origin = origin;
    }

    synchronized void close() {
        closed = true;
        csrf = null;
        cookies.getCookieStore().removeAll();
    }

    JSONObject login(String username, String password) throws IOException, JSONException {
        JSONObject challenge = get("/v1/auth/challenge");
        if (!challenge.optBoolean("configured")) throw new IOException("请先在服务端设置观衡账号");
        JSONObject result = (JSONObject) request("POST", "/v1/auth/login",
                object("username", username, "password", password), challenge.getString("csrf"));
        return acceptSession(result);
    }

    JSONObject session(boolean activity) throws IOException, JSONException {
        JSONObject result = activity ? write("POST", "/v1/auth/activity", null) : get("/v1/auth/session");
        return acceptSession(result);
    }

    private synchronized JSONObject acceptSession(JSONObject data) throws IOException, JSONException {
        if (closed) throw new IOException("会话已关闭");
        csrf = data.getString("csrf");
        return data;
    }

    JSONObject get(String path) throws IOException, JSONException {
        return (JSONObject) request("GET", path, null, null);
    }

    JSONArray array(String path) throws IOException, JSONException {
        return (JSONArray) request("GET", path, null, null);
    }

    JSONObject write(String method, String path, JSONObject data) throws IOException, JSONException {
        String proof;
        synchronized (this) {
            if (csrf == null) throw new ResponseError(401, "请重新登录观衡");
            proof = csrf;
        }
        return (JSONObject) request(method, path, data, proof);
    }

    private Object request(String method, String path, JSONObject data, String proof)
            throws IOException, JSONException {
        if (!path.startsWith("/v1/") && !path.startsWith("/admin/api/")) {
            throw new IOException("请求路径不受支持");
        }
        URI url = URI.create(origin + path);
        if (!origin.contains(url.toString()) || url.getRawFragment() != null) {
            throw new IOException("请求地址与当前服务器不一致");
        }
        URL endpoint = url.toURL();
        // Respect Android's proxy for HTTPS. The debug-only loopback server stays local.
        HttpURLConnection connection = (HttpURLConnection) ("https".equals(url.getScheme())
                ? endpoint.openConnection()
                : endpoint.openConnection(Proxy.NO_PROXY));
        try {
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setConnectTimeout(6000);
            connection.setReadTimeout(18000);
            connection.setRequestMethod(method);
            connection.setRequestProperty("Accept", "application/json");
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
                if (status >= 400) {
                    String detail = "服务器返回 " + status;
                    String code = "";
                    if (stream != null) {
                        try {
                            JSONObject error = new JSONObject(readText(stream, 64 * 1024));
                            Object description = error.opt("detail");
                            if (description instanceof JSONObject item) {
                                code = item.optString("code");
                                description = item.opt("message");
                            }
                            if (description instanceof String message && message.length() <= 500) detail = message;
                        } catch (JSONException ignored) { }
                    }
                    throw new ResponseError(status, code, detail);
                }
                return new JSONTokener(readText(stream, 8 * 1024 * 1024)).nextValue();
            }
        } finally {
            connection.disconnect();
        }
    }

    private static String readText(InputStream stream, int limit) throws IOException {
        ByteArrayOutputStream result = new ByteArrayOutputStream();
        byte[] bytes = new byte[8192];
        for (int count; (count = stream.read(bytes)) != -1; ) {
            if (result.size() + count > limit) throw new IOException("服务器响应超出读取范围");
            result.write(bytes, 0, count);
        }
        return result.toString("UTF-8");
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
