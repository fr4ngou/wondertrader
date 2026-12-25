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
 * Android Keystore-protected persistent store for server-issued opaque session tokens
 * and optional user-opted-in login credentials. Entries are AES-256-GCM encrypted and
 * bound to their ServerOrigin via AAD; nothing sensitive is logged.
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

    synchronized boolean save(ServerOrigin origin, String sessionToken) {
        if (origin == null || !SessionVaultCodec.isValidToken(sessionToken)) return false;
        try {
            String payload = SessionVaultCodec.encodePayload(sessionToken, System.currentTimeMillis());
            return encryptSlot(origin, SessionVaultCodec.originSlotKey(origin.toString()), payload);
        } catch (IllegalArgumentException invalid) {
            return false;
        }
    }

    synchronized String load(ServerOrigin origin) {
        if (origin == null) return null;
        String slot = SessionVaultCodec.originSlotKey(origin.toString());
        String raw = decryptSlot(origin, slot);
        if (raw == null) return null;
        SessionVaultCodec.Payload payload = SessionVaultCodec.decodePayload(raw);
        if (payload == null) {
            removeSlot(slot);
            return null;
        }
        return payload.token();
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clear(ServerOrigin origin) {
        if (origin == null) return;
        prefs.edit().remove(SessionVaultCodec.originSlotKey(origin.toString())).commit();
    }

    synchronized boolean saveCredentials(ServerOrigin origin, String username, String password) {
        if (origin == null) return false;
        try {
            String payload = SessionVaultCodec.encodeCredentials(username, password, System.currentTimeMillis());
            return encryptSlot(origin, SessionVaultCodec.credentialSlotKey(origin.toString()), payload);
        } catch (IllegalArgumentException invalid) {
            return false;
        }
    }

    synchronized SessionVaultCodec.Credentials loadCredentials(ServerOrigin origin) {
        if (origin == null) return null;
        String slot = SessionVaultCodec.credentialSlotKey(origin.toString());
        String raw = decryptSlot(origin, slot);
        if (raw == null) return null;
        SessionVaultCodec.Credentials creds = SessionVaultCodec.decodeCredentials(raw);
        if (creds == null) {
            removeSlot(slot);
            return null;
        }
        return creds;
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clearCredentials(ServerOrigin origin) {
        if (origin == null) return;
        prefs.edit().remove(SessionVaultCodec.credentialSlotKey(origin.toString())).commit();
    }

    @SuppressLint("ApplySharedPref")
    synchronized void saveLoginPrefs(ServerOrigin origin, String username, boolean rememberPassword) {
        if (origin == null) return;
        String base = SessionVaultCodec.credentialSlotKey(origin.toString());
        SharedPreferences.Editor editor = prefs.edit();
        if (username != null && !username.isEmpty()) editor.putString("u:" + base, username);
        else editor.remove("u:" + base);
        editor.putBoolean("r:" + base, rememberPassword);
        editor.commit();
    }

    synchronized String loadLastUsername(ServerOrigin origin) {
        if (origin == null) return "";
        String base = SessionVaultCodec.credentialSlotKey(origin.toString());
        return prefs.getString("u:" + base, "");
    }

    synchronized boolean loadRememberPassword(ServerOrigin origin) {
        if (origin == null) return true;
        String base = SessionVaultCodec.credentialSlotKey(origin.toString());
        return prefs.getBoolean("r:" + base, true);
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clearOriginAll(ServerOrigin origin) {
        if (origin == null) return;
        String originText = origin.toString();
        String credKey = SessionVaultCodec.credentialSlotKey(originText);
        prefs.edit()
                .remove(SessionVaultCodec.originSlotKey(originText))
                .remove(credKey)
                .remove("u:" + credKey)
                .remove("r:" + credKey)
                .commit();
    }

    @SuppressLint("ApplySharedPref")
    synchronized void clearAll() {
        prefs.edit().clear().commit();
    }

    @SuppressLint("ApplySharedPref")
    private boolean encryptSlot(ServerOrigin origin, String slotKey, String payload) {
        String originText = origin.toString();
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                SecretKey key = getOrCreateKey();
                Cipher cipher = Cipher.getInstance(TRANSFORMATION);
                cipher.init(Cipher.ENCRYPT_MODE, key);
                cipher.updateAAD(SessionVaultCodec.originAad(originText));
                byte[] ciphertext = cipher.doFinal(payload.getBytes(StandardCharsets.UTF_8));
                String envelope = SessionVaultCodec.pack(cipher.getIV(), ciphertext);
                return prefs.edit().putString(slotKey, envelope).commit();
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

    private String decryptSlot(ServerOrigin origin, String slotKey) {
        String originText = origin.toString();
        String envelope = prefs.getString(slotKey, "");
        if (envelope.isEmpty()) return null;
        SessionVaultCodec.Unpacked unpacked = SessionVaultCodec.unpack(envelope);
        if (unpacked == null) {
            removeSlot(slotKey);
            return null;
        }
        try {
            KeyStore ks = KeyStore.getInstance(ANDROID_KEYSTORE);
            ks.load(null);
            if (!ks.containsAlias(KEY_ALIAS)) {
                removeSlot(slotKey);
                return null;
            }
            SecretKey key = (SecretKey) ks.getKey(KEY_ALIAS, null);
            if (key == null) {
                removeSlot(slotKey);
                return null;
            }
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, unpacked.iv()));
            cipher.updateAAD(SessionVaultCodec.originAad(originText));
            byte[] plaintext = cipher.doFinal(unpacked.ciphertext());
            return new String(plaintext, StandardCharsets.UTF_8);
        } catch (GeneralSecurityException | IOException | RuntimeException failure) {
            removeSlot(slotKey);
            return null;
        }
    }

    @SuppressLint("ApplySharedPref")
    private void removeSlot(String slotKey) {
        prefs.edit().remove(slotKey).commit();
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
