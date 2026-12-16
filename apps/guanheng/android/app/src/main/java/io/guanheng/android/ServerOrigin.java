package io.guanheng.android;

import java.net.URI;
import java.util.Locale;

/** The app trusts exactly the destination entered on the native connection screen. */
final class ServerOrigin {
    private final String scheme;
    private final String host;
    private final int port;

    private ServerOrigin(String scheme, String host, int port) {
        this.scheme = scheme;
        this.host = host;
        this.port = port;
    }

    static ServerOrigin fromAddress(String value, boolean loopbackDebug) {
        URI uri = URI.create(value.trim());
        String path = uri.getRawPath();
        if (uri.getRawQuery() != null || uri.getRawFragment() != null
                || !(path == null || path.isEmpty() || path.equals("/"))) {
            throw new IllegalArgumentException("Use a server origin");
        }
        ServerOrigin origin = fromUri(uri);
        if (!origin.scheme.equals("https") && !(loopbackDebug && origin.scheme.equals("http")
                && origin.host.equals("127.0.0.1") && origin.port != 80)) {
            throw new IllegalArgumentException("HTTPS is required");
        }
        return origin;
    }

    private static ServerOrigin fromUri(URI uri) {
        if (uri.getHost() == null || uri.getRawUserInfo() != null || uri.getScheme() == null) {
            throw new IllegalArgumentException("Invalid HTTP origin");
        }
        String scheme = uri.getScheme().toLowerCase(Locale.ROOT);
        if (!scheme.equals("https") && !scheme.equals("http")) {
            throw new IllegalArgumentException("Invalid HTTP scheme");
        }
        int port = uri.getPort() == -1 ? defaultPort(scheme) : uri.getPort();
        if (port < 1 || port > 65535 || uri.getRawAuthority().endsWith(":")) {
            throw new IllegalArgumentException("Invalid port");
        }
        return new ServerOrigin(scheme, uri.getHost().toLowerCase(Locale.ROOT), port);
    }

    boolean contains(String url) {
        try {
            return toString().equals(fromUri(URI.create(url)).toString());
        } catch (IllegalArgumentException | NullPointerException error) {
            return false;
        }
    }

    static boolean externalHttps(String url) {
        try {
            return fromUri(URI.create(url)).scheme.equals("https");
        } catch (IllegalArgumentException error) {
            return false;
        }
    }

    private static int defaultPort(String scheme) {
        return scheme.equals("https") ? 443 : 80;
    }

    @Override
    public String toString() {
        return scheme + "://" + host + (port == defaultPort(scheme) ? "" : ":" + port);
    }
}
