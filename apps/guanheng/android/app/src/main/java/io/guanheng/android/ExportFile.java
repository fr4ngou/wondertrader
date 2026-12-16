package io.guanheng.android;

import android.content.ContentResolver;
import android.net.Uri;
import android.webkit.CookieManager;

import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URI;
import java.nio.file.Files;
import java.util.Locale;

/** Save only the same-origin, read-only exports offered by the web application. */
record ExportFile(String url, String mime, int filename) {
    private static final long MAX_BYTES = 32L * 1024 * 1024;

    static ExportFile forUrl(ServerOrigin origin, String url) {
        if (!origin.contains(url)) return null;
        URI uri = URI.create(url);
        if (uri.getRawFragment() != null) return null;
        if (uri.getRawQuery() == null) {
            if (uri.getRawPath().equals("/admin/api/config/export")) {
                return new ExportFile(url, "application/json", R.string.default_json);
            }
            if (uri.getRawPath().equals("/admin/api/diagnostics")) {
                return new ExportFile(url, "application/zip", R.string.default_zip);
            }
        }
        if (uri.getRawPath().equals("/v1/ui/market-observation/exports")) {
            String format = Uri.parse(url).getQueryParameter("format");
            if (format == null) return null;
            return switch (format) {
                case "csv" -> new ExportFile(url, "text/csv", R.string.default_csv);
                case "json" -> new ExportFile(url, "application/json", R.string.observation_json);
                case "jsonl" -> new ExportFile(url, "application/x-ndjson", R.string.observation_jsonl);
                default -> null;
            };
        }
        return null;
    }

    String currentCookie() {
        return CookieManager.getInstance().getCookie(url);
    }

    void save(File cache, ContentResolver provider, Uri destination, String cookie) throws IOException {
        File temp = File.createTempFile("guanheng-export-", ".tmp", cache);
        try {
            receive(temp, cookie);
            try (OutputStream output = provider.openOutputStream(destination, "wt")) {
                if (output == null) throw new IOException("Unable to open destination");
                Files.copy(temp.toPath(), output);
            }
        } finally {
            temp.delete();
        }
    }

    private void receive(File temp, String cookie) throws IOException {
        HttpURLConnection connection = (HttpURLConnection) URI.create(url).toURL().openConnection();
        try {
            connection.setInstanceFollowRedirects(false);
            connection.setUseCaches(false);
            connection.setConnectTimeout(10000);
            connection.setReadTimeout(15000);
            connection.setRequestProperty("Accept", mime);
            if (cookie != null && !cookie.isEmpty()) connection.setRequestProperty("Cookie", cookie);
            String contentType = connection.getContentType();
            if (connection.getResponseCode() != 200 || contentType == null
                    || !mime.equals(contentType.split(";", 2)[0].trim().toLowerCase(Locale.ROOT))
                    || connection.getContentLengthLong() > MAX_BYTES) {
                throw new IOException("Unexpected export response");
            }
            String snapshot = Uri.parse(url).getQueryParameter("snapshot_id");
            if (snapshot != null && !snapshot.equals(connection.getHeaderField("X-Observation-Snapshot"))) {
                throw new IOException("Observation snapshot was changed");
            }
            try (InputStream input = connection.getInputStream();
                 OutputStream output = new FileOutputStream(temp)) {
                byte[] buffer = new byte[16384];
                long total = 0;
                for (int size; (size = input.read(buffer)) != -1; ) {
                    total += size;
                    if (total > MAX_BYTES) throw new IOException("Export exceeds size limit");
                    output.write(buffer, 0, size);
                }
            }
        } finally {
            connection.disconnect();
        }
    }
}
