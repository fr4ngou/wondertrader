package io.guanheng.android;

import org.junit.Test;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;

public class SessionVaultCodecTest {
    @Test
    public void isolatesSlotKeysAndAadByOrigin() {
        String k1 = SessionVaultCodec.originSlotKey("https://a.example");
        String k2 = SessionVaultCodec.originSlotKey("https://b.example");
        String k3 = SessionVaultCodec.originSlotKey("http://127.0.0.1:19120");
        assertEquals(k1, SessionVaultCodec.originSlotKey("https://a.example"));
        assertNotEquals(k1, k2);
        assertNotEquals(k1, k3);
        assertTrue(k1.startsWith("s:") && k1.length() == 66);
        assertArrayEquals("https://a.example".getBytes(java.nio.charset.StandardCharsets.UTF_8),
                SessionVaultCodec.originAad("https://a.example"));
    }

    @Test
    public void packsAndUnpacksEnvelopeStrictly() {
        byte[] iv = new byte[12];
        for (int i = 0; i < iv.length; i++) iv[i] = (byte) i;
        byte[] ct = new byte[]{1, 2, 3, 4, 5, 6};
        String packed = SessionVaultCodec.pack(iv, ct);
        SessionVaultCodec.Unpacked unpacked = SessionVaultCodec.unpack(packed);
        assertNotNull(unpacked);
        assertArrayEquals(iv, unpacked.iv());
        assertArrayEquals(ct, unpacked.ciphertext());
        assertNull(SessionVaultCodec.unpack("v2:abc:def"));
        assertNull(SessionVaultCodec.unpack("v1:short:YWJj"));
        assertNull(SessionVaultCodec.unpack("v1:invalid!!!:YWJj"));
        assertNull(SessionVaultCodec.unpack(""));
        assertThrows(IllegalArgumentException.class, () -> SessionVaultCodec.pack(new byte[8], ct));
    }

    @Test
    public void encodesAndDecodesTokenPayloadSafely() {
        String encoded = SessionVaultCodec.encodePayload("tok_AbC-123", 1735000000000L);
        SessionVaultCodec.Payload payload = SessionVaultCodec.decodePayload(encoded);
        assertNotNull(payload);
        assertEquals("tok_AbC-123", payload.token());
        assertEquals(1735000000000L, payload.savedAtMs());

        assertFalse(SessionVaultCodec.isValidToken(""));
        assertFalse(SessionVaultCodec.isValidToken("bad token"));
        assertFalse(SessionVaultCodec.isValidToken("bad;token"));
        assertFalse(SessionVaultCodec.isValidToken("bad\ntoken"));
        assertNull(SessionVaultCodec.decodePayload("s1\n123\nbad;tok"));
        assertNull(SessionVaultCodec.decodePayload("s0\n123\ntok"));
        assertNull(SessionVaultCodec.decodePayload("s1\n-5\ntok"));
    }
}
