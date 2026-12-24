package io.guanheng.android;

import android.annotation.SuppressLint;
import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * Android Keystore-protected persistent store for server-issued opaque session tokens ONLY.
 * Passwords are never stored or logged. Each entry is AES/GCM encrypted and bound to its ServerOrigin via AAD.
 */
final class NativeSessionStore {
    private static final String ANDROID_KEYSTORE = "AndroidKeyStore";
    private static final String KEY_ALIAS = "io.guanheng.android.session.v1";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final String PREFS_NAME = "guanheng_session_vault";
    private static final int GCM_TAG_BITS = 128;

    private final SharedPreferences prefs;

    NativeSessionStore(Context context) {
        this.prefs = context.getApplicationContext().getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
    }

    @SuppressLint("ApplySharedPref")
    synchronized boolean save(ServerOrigin origin, String sessionToken) {
        if (origin == null || !SessionVaultCodec.isValidToken(sessionToken)) return false;
        String originText = origin.toString();
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                SecretKey key = getOrCreateKey();
                Cipher cipher = Cipher.getInstance(TRANSFORMATION);
                cipher.init(Cipher.ENCRYPT_MODE, key);
                cipher.updateAAD(SessionVaultCodec.originAad(originText));
                String payload = SessionVaultCodec.encodePayload(sessionToken, System.currentTimeMillis());
                byte[] ciphertext = cipher.doFinal(payload.getBytes(StandardCharsets.UTF_8));
                String envelope = SessionVaultCodec.pack(cipher.getIV(), ciphertext);
                return prefs.edit().putString(SessionVaultCodec.originSlotKey(originText), envelope).commit();
            } catch (IllegalArgumentException | IOException failure) {
                return false;
            } catch (GeneralSecurityException | RuntimeException failure) {
                if (attempt == 0) {
                    resetKey();
                }
            }
        }
        return false;
    }

    private void resetKey() {
        try {
            KeyStore ks = KeyStore.getInstance(ANDROID_KEYSTORE);
            ks.load(null);
            if (ks.containsAlias(KEY_ALIAS)) ks.deleteEntry(KEY_ALIAS);
        } catch (GeneralSecurityException | IOException | RuntimeException ignored) { }
        try {
            clearAll();
        } catch (RuntimeException ignored) { }
    }

    synchronized String load(ServerOrigin origin) {
        if (origin == null) return null;
        String originText = origin.toString();
        String slot = SessionVaultCodec.originSlotKey(originText);
        String envelope = prefs.getString(slot, "");
        if (envelope.isEmpty()) return null;
        SessionVaultCodec.Unpacked unpacked = SessionVaultCodec.unpack(envelope);
        if (unpacked == null) {
            clear(origin);
            return null;
        }
        try {
            KeyStore ks = KeyStore.getInstance(ANDROID_KEYSTORE);
            ks.load(null);
            if (!ks.containsAlias(KEY_ALIAS)) {
                clear(origin);
                return null;
            }
            SecretKey key = (SecretKey) ks.getKey(KEY_ALIAS, null);
            if (key == null) {
                clear(origin);
                return null;
            }
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, unpacked.iv()));
            cipher.updateAAD(SessionVaultCodec.originAad(originText));
            byte[] plaintext = cipher.doFinal(unpacked.ciphertext());
            SessionVaultCodec.Payload payload = SessionVaultCodec.decodePayload(
                    new String(plaintext, StandardCharsets.UTF_8));
            if (payload == null) {
                clear(origin);
                return null;
            }
            return payload.token();
        } catch (GeneralSecurityException | IOException | RuntimeException failure) {
            clear(origin);
            return null;
        }
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clear(ServerOrigin origin) {
        if (origin == null) return;
        prefs.edit().remove(SessionVaultCodec.originSlotKey(origin.toString())).commit();
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clearAll() {
        prefs.edit().clear().commit();
    }

    private SecretKey getOrCreateKey() throws GeneralSecurityException, IOException {
        KeyStore ks = KeyStore.getInstance(ANDROID_KEYSTORE);
        ks.load(null);
        if (ks.containsAlias(KEY_ALIAS)) {
            SecretKey existing = (SecretKey) ks.getKey(KEY_ALIAS, null);
            if (existing != null) return existing;
            ks.deleteEntry(KEY_ALIAS);
        }
        KeyGenerator generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE);
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                .build();
        generator.init(spec);
        return generator.generateKey();
    }
}
