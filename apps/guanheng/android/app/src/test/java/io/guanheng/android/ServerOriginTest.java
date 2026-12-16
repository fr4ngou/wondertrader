package io.guanheng.android;

import org.junit.Test;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

public class ServerOriginTest {
    @Test
    public void comparesSchemeHostAndEffectivePort() {
        ServerOrigin server = ServerOrigin.fromAddress("https://GH.example.com:443/", false);
        assertEquals("https://gh.example.com", server.toString());
        assertTrue(server.contains("https://gh.example.com:443/management?tab=settings"));
        assertFalse(server.contains("https://gh.example.com:8443/"));
        assertFalse(server.contains("https://gh.example.com.other.example/"));
        assertFalse(server.contains("https://other.example@gh.example.com/"));
        assertFalse(server.contains("http://gh.example.com/"));
        assertFalse(server.contains("file:///data/local/tmp/test"));
    }

    @Test
    public void expectsAFullOrigin() {
        for (String address : new String[]{"gh.example.com", "https://", "https://gh.example.com:65536",
                "https://gh.example.com:", "https://gh.example.com/path", "https://gh.example.com/#x",
                "https://gh.example.com?account=other", "https://user@gh.example.com"}) {
            assertThrows(address, IllegalArgumentException.class, () -> ServerOrigin.fromAddress(address, true));
        }
        assertEquals("https://[::1]:8443", ServerOrigin.fromAddress("https://[::1]:8443", false).toString());
    }

    @Test
    public void allowsExplicitLoopbackHttpOnlyInDebug() {
        assertThrows(IllegalArgumentException.class,
                () -> ServerOrigin.fromAddress("http://127.0.0.1:19120", false));
        assertThrows(IllegalArgumentException.class,
                () -> ServerOrigin.fromAddress("http://10.0.2.2:19120", true));
        assertThrows(IllegalArgumentException.class,
                () -> ServerOrigin.fromAddress("http://127.0.0.1", true));
        assertTrue(ServerOrigin.fromAddress("http://127.0.0.1:19120", true)
                .contains("http://127.0.0.1:19120/v1/auth/session"));
    }
}
