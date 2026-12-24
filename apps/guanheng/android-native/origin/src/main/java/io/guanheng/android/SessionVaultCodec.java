package io.guanheng.android;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.Base64;

/** Pure-JVM origin-bound envelope codec for Android Keystore persistent session tokens. */
final class SessionVaultCodec {
    static final int GCM_IV_BYTES = 12;
    private static final String ENVELOPE_PREFIX = "v1";
    private static final String PAYLOAD_PREFIX = "s1";

    record Unpacked(byte[] iv, byte[] ciphertext) { }
    record Payload(String token, long savedAtMs) { }

    private SessionVaultCodec() { }

    static String originSlotKey(String origin) {
        if (origin == null || origin.trim().isEmpty()) throw new IllegalArgumentException("origin required");
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256")
                    .digest(origin.trim().getBytes(StandardCharsets.UTF_8));
            StringBuilder hex = new StringBuilder(2 + digest.length * 2);
            hex.append("s:");
            for (byte b : digest) hex.append(Character.forDigit((b >>> 4) & 0x0f, 16))
                    .append(Character.forDigit(b & 0x0f, 16));
            return hex.toString();
        } catch (NoSuchAlgorithmException impossible) {
            throw new IllegalStateException("SHA-256 unavailable", impossible);
        }
    }

    static byte[] originAad(String origin) {
        if (origin == null || origin.trim().isEmpty()) throw new IllegalArgumentException("origin required");
        return origin.trim().getBytes(StandardCharsets.UTF_8);
    }

    static String pack(byte[] iv, byte[] ciphertext) {
        if (iv == null || iv.length != GCM_IV_BYTES) throw new IllegalArgumentException("invalid IV length");
        if (ciphertext == null || ciphertext.length == 0) throw new IllegalArgumentException("empty ciphertext");
        Base64.Encoder encoder = Base64.getEncoder();
        return ENVELOPE_PREFIX + ":" + encoder.encodeToString(iv) + ":" + encoder.encodeToString(ciphertext);
    }

    static Unpacked unpack(String encoded) {
        if (encoded == null || encoded.trim().isEmpty()) return null;
        String[] parts = encoded.split(":", -1);
        if (parts.length != 3 || !ENVELOPE_PREFIX.equals(parts[0])) return null;
        try {
            byte[] iv = Base64.getDecoder().decode(parts[1]);
            byte[] ct = Base64.getDecoder().decode(parts[2]);
            if (iv.length != GCM_IV_BYTES || ct.length == 0) return null;
            return new Unpacked(iv, ct);
        } catch (IllegalArgumentException badBase64) {
            return null;
        }
    }

    static boolean isValidToken(String token) {
        if (token == null || token.isEmpty() || token.length() > 1024) return false;
        for (int i = 0; i < token.length(); i++) {
            char c = token.charAt(i);
            if (c <= 0x20 || c >= 0x7f || c == ';' || c == ',' || c == '"' || c == '\\') return false;
        }
        return true;
    }

    static String encodePayload(String token, long savedAtMs) {
        if (!isValidToken(token)) throw new IllegalArgumentException("invalid session token");
        if (savedAtMs < 0) throw new IllegalArgumentException("invalid timestamp");
        return PAYLOAD_PREFIX + "\n" + savedAtMs + "\n" + token;
    }

    static Payload decodePayload(String raw) {
        if (raw == null || raw.isEmpty()) return null;
        String[] lines = raw.split("\n", -1);
        if (lines.length != 3 || !PAYLOAD_PREFIX.equals(lines[0])) return null;
        try {
            long savedAt = Long.parseLong(lines[1]);
            if (savedAt < 0 || !isValidToken(lines[2])) return null;
            return new Payload(lines[2], savedAt);
        } catch (NumberFormatException badTime) {
            return null;
        }
    }
}
