package com.nodaysidle.kurek;

import android.content.Context;
import android.content.SharedPreferences;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.util.Log;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import java.util.Arrays;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/**
 * Shared preferences wrapper with Android Keystore AES-256/GCM encryption for the
 * bearer token at rest. Transparently migrates legacy plaintext tokens stored under
 * "kurek_token" in "kurek_prefs" so existing installations keep their configuration.
 */
public final class KurekPrefs {
    private static final String TAG = "KurekPrefs";
    static final String PREFS_NAME = "kurek_prefs";

    private static final String KEY_HOST = "kurek_host";
    private static final String KEY_PORT = "kurek_port";
    private static final String KEY_TOKEN_LEGACY = "kurek_token";
    private static final String KEY_TOKEN_ENC = "kurek_token_enc";
    private static final String KEY_SPEAK_OUT_LOUD = "kurek_speak_out_loud";
    private static final String KEY_ASKED_NOTIFICATIONS = "kurek_asked_notifications";

    private static final int DEFAULT_PORT = 8790;
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String KEY_ALIAS = "kurek_remote_token_aes_v1";
    private static final String TRANSFORMATION = "AES/GCM/NoPadding";
    private static final int GCM_IV_LENGTH = 12;
    private static final int GCM_TAG_BITS = 128;

    private static final Object TOKEN_LOCK = new Object();

    private KurekPrefs() {}

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext().getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
    }

    public static String getHost(Context ctx) {
        String host = prefs(ctx).getString(KEY_HOST, "");
        return host != null ? host.trim() : "";
    }

    public static int getPort(Context ctx) {
        int port = prefs(ctx).getInt(KEY_PORT, DEFAULT_PORT);
        return (port > 0 && port <= 65535) ? port : DEFAULT_PORT;
    }

    public static String getToken(Context ctx) {
        synchronized (TOKEN_LOCK) {
            SharedPreferences sp = prefs(ctx);
            String legacy = sp.getString(KEY_TOKEN_LEGACY, null);
            if (legacy != null && !legacy.trim().isEmpty()) {
                String clean = legacy.trim();
                String encrypted = encryptToken(clean);
                if (encrypted != null && clean.equals(decryptToken(encrypted))) {
                    sp.edit()
                            .putString(KEY_TOKEN_ENC, encrypted)
                            .remove(KEY_TOKEN_LEGACY)
                            .apply();
                }
                return clean;
            }

            String encoded = sp.getString(KEY_TOKEN_ENC, null);
            if (encoded == null || encoded.isEmpty()) {
                return "";
            }
            String decrypted = decryptToken(encoded);
            return decrypted != null ? decrypted.trim() : "";
        }
    }

    public static boolean isSpeakOutLoud(Context ctx) {
        return prefs(ctx).getBoolean(KEY_SPEAK_OUT_LOUD, false);
    }

    public static void setSpeakOutLoud(Context ctx, boolean speak) {
        prefs(ctx).edit().putBoolean(KEY_SPEAK_OUT_LOUD, speak).apply();
    }

    public static void save(Context ctx, String host, int port, String token, boolean speak) {
        String cleanHost = host != null ? host.trim() : "";
        int cleanPort = (port > 0 && port <= 65535) ? port : DEFAULT_PORT;
        String cleanToken = token != null ? token.trim() : "";

        synchronized (TOKEN_LOCK) {
            SharedPreferences.Editor editor = prefs(ctx).edit()
                    .putString(KEY_HOST, cleanHost)
                    .putInt(KEY_PORT, cleanPort)
                    .putBoolean(KEY_SPEAK_OUT_LOUD, speak);

            if (cleanToken.isEmpty()) {
                editor.remove(KEY_TOKEN_ENC).remove(KEY_TOKEN_LEGACY);
            } else {
                String encrypted = encryptToken(cleanToken);
                if (encrypted != null) {
                    editor.putString(KEY_TOKEN_ENC, encrypted).remove(KEY_TOKEN_LEGACY);
                } else {
                    // Fallback only if Keystore is unavailable on a broken device image.
                    editor.putString(KEY_TOKEN_LEGACY, cleanToken).remove(KEY_TOKEN_ENC);
                }
            }
            editor.apply();
        }
    }

    public static boolean isConfigured(Context ctx) {
        return !getHost(ctx).isEmpty() && !getToken(ctx).isEmpty();
    }

    public static boolean hasAskedNotifications(Context ctx) {
        return prefs(ctx).getBoolean(KEY_ASKED_NOTIFICATIONS, false);
    }

    public static void markAskedNotifications(Context ctx) {
        prefs(ctx).edit().putBoolean(KEY_ASKED_NOTIFICATIONS, true).apply();
    }

    private static SecretKey getOrCreateSecretKey() throws Exception {
        KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
        ks.load(null);
        if (ks.containsAlias(KEY_ALIAS)) {
            KeyStore.Entry entry = ks.getEntry(KEY_ALIAS, null);
            if (entry instanceof KeyStore.SecretKeyEntry) {
                return ((KeyStore.SecretKeyEntry) entry).getSecretKey();
            }
        }
        KeyGenerator keyGen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER);
        KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT
        )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .setRandomizedEncryptionRequired(true)
                .build();
        keyGen.init(spec);
        return keyGen.generateKey();
    }

    private static String encryptToken(String plaintext) {
        try {
            SecretKey key = getOrCreateSecretKey();
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.ENCRYPT_MODE, key);
            byte[] iv = cipher.getIV();
            if (iv == null || iv.length != GCM_IV_LENGTH) {
                return null;
            }
            byte[] ciphertext = cipher.doFinal(plaintext.getBytes(StandardCharsets.UTF_8));
            byte[] combined = new byte[GCM_IV_LENGTH + ciphertext.length];
            System.arraycopy(iv, 0, combined, 0, GCM_IV_LENGTH);
            System.arraycopy(ciphertext, 0, combined, GCM_IV_LENGTH, ciphertext.length);
            return Base64.encodeToString(combined, Base64.NO_WRAP);
        } catch (Exception e) {
            Log.w(TAG, "Failed to encrypt token via AndroidKeyStore", e);
            return null;
        }
    }

    private static String decryptToken(String encoded) {
        try {
            byte[] combined = Base64.decode(encoded, Base64.NO_WRAP);
            if (combined.length <= GCM_IV_LENGTH) {
                return null;
            }
            byte[] iv = Arrays.copyOfRange(combined, 0, GCM_IV_LENGTH);
            byte[] ciphertext = Arrays.copyOfRange(combined, GCM_IV_LENGTH, combined.length);
            SecretKey key = getOrCreateSecretKey();
            Cipher cipher = Cipher.getInstance(TRANSFORMATION);
            cipher.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(GCM_TAG_BITS, iv));
            byte[] plain = cipher.doFinal(ciphertext);
            return new String(plain, StandardCharsets.UTF_8);
        } catch (Exception e) {
            Log.w(TAG, "Failed to decrypt token via AndroidKeyStore", e);
            return null;
        }
    }
}
