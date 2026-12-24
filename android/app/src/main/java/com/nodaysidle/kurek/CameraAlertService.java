package com.nodaysidle.kurek;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.ServiceInfo;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;
import android.os.Build;
import android.os.Environment;
import android.os.IBinder;
import android.provider.MediaStore;

import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.app.ServiceCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.OutputStream;
import java.text.SimpleDateFormat;
import java.util.Date;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicReference;

import okhttp3.Call;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;

/**
 * Lightweight background poller that receives camera arrival alerts from the
 * Kurek daemon over Tailscale (/remote/alerts), saves each snapshot to
 * Pictures/doorcam/, and posts a native Android notification with the photo.
 * Uses shared KurekHttp OkHttpClient with exponential backoff on failures.
 */
public class CameraAlertService extends Service {
    private static final String KEY_LAST_ALERT_ID = "kurek_last_alert_id_v2";

    private static final String CHANNEL_MONITOR = "camera_monitor";
    private static final String CHANNEL_EVENTS = "kurek_events";
    private static final String CHANNEL_ALERTS = "camera_alerts";
    private static final int MONITOR_NOTIFICATION_ID = 20;
    private static final int ALERT_NOTIFICATION_BASE = 200;

    private static final long BASE_POLL_INTERVAL_MS = 10_000L;
    private static final long MAX_BACKOFF_INTERVAL_MS = 60_000L;

    private final Object threadLock = new Object();
    private final AtomicReference<Call> activeCall = new AtomicReference<>();
    private volatile boolean running = false;
    private Thread pollThread;

    public static void startIfConfigured(Context context) {
        if (!KurekPrefs.isConfigured(context)) {
            return;
        }
        Intent intent = new Intent(context, CameraAlertService.class);
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(intent);
            } else {
                context.startService(intent);
            }
        } catch (Exception ignored) {
            // Foreground service restrictions when launched in restricted background states.
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        ensureChannels();
        ServiceCompat.startForeground(
                this,
                MONITOR_NOTIFICATION_ID,
                buildMonitorNotification(),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        );
        synchronized (threadLock) {
            if (!running) {
                running = true;
                pollThread = new Thread(this::pollLoop, "kurek-alert-poller");
                pollThread.start();
            }
        }
        return START_STICKY;
    }

    private void pollLoop() {
        long backoffMs = BASE_POLL_INTERVAL_MS;
        while (running && !Thread.currentThread().isInterrupted()) {
            boolean ok = false;
            try {
                ok = pollOnce();
                if (ok && running) pollEvents();
            } catch (Exception ignored) {
                // Transient Tailscale / Wi-Fi hiccups are retried with exponential backoff.
            }

            long sleepMs;
            if (ok) {
                backoffMs = BASE_POLL_INTERVAL_MS;
                sleepMs = BASE_POLL_INTERVAL_MS;
            } else {
                sleepMs = backoffMs;
                backoffMs = Math.min(backoffMs * 2L, MAX_BACKOFF_INTERVAL_MS);
            }

            if (!running) {
                break;
            }
            try {
                Thread.sleep(sleepMs);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                break;
            }
        }
    }

    // Acknowledge only after Android accepts the notification. A lost response
    // replaces the same notification on retry instead of posting a duplicate.
    private void pollEvents() throws Exception {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm == null || !nm.areNotificationsEnabled()) return;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = nm.getNotificationChannel(CHANNEL_EVENTS);
            if (channel == null || channel.getImportance() == NotificationManager.IMPORTANCE_NONE) return;
        }
        String base = "http://" + KurekPrefs.getHost(this) + ":" + KurekPrefs.getPort(this) + "/remote/events";
        String auth = "Bearer " + KurekPrefs.getToken(this);
        Request req = new Request.Builder().url(base).header("Authorization", auth).build();
        Call call = KurekHttp.alertClient().newCall(req);
        activeCall.set(call);
        JSONArray events;
        try (Response response = call.execute()) {
            if (!response.isSuccessful() || response.body() == null) return;
            events = new JSONObject(response.body().string()).optJSONArray("events");
        } finally {
            activeCall.compareAndSet(call, null);
        }
        if (events == null) return;
        for (int i = 0; running && i < events.length(); i++) {
            JSONObject event = events.getJSONObject(i);
            long id = event.getLong("id");
            String message = event.getString("message");
            PendingIntent open = PendingIntent.getActivity(this, 0,
                    new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            nm.notify("event-" + id, 1, new NotificationCompat.Builder(this, CHANNEL_EVENTS)
                    .setSmallIcon(R.drawable.ic_mic).setContentTitle("Kurek · " + event.getString("kind"))
                    .setContentText(message).setStyle(new NotificationCompat.BigTextStyle().bigText(message))
                    .setVisibility(NotificationCompat.VISIBILITY_PRIVATE).setContentIntent(open)
                    .setOnlyAlertOnce(true).setAutoCancel(true).build());
            okhttp3.RequestBody body = okhttp3.RequestBody.create(
                    new JSONObject().put("id", id).toString(), okhttp3.MediaType.get("application/json"));
            Request ack = new Request.Builder().url(base + "/ack").header("Authorization", auth).post(body).build();
            Call delivery = KurekHttp.alertClient().newCall(ack);
            activeCall.set(delivery);
            try (Response response = delivery.execute()) {
                if (!response.isSuccessful()) return;
            } finally {
                activeCall.compareAndSet(delivery, null);
            }
        }
    }

    private boolean pollOnce() throws Exception {
        String host = KurekPrefs.getHost(this);
        int port = KurekPrefs.getPort(this);
        String token = KurekPrefs.getToken(this);
        if (host.isEmpty() || token.isEmpty()) {
            return false;
        }
        SharedPreferences sp = getSharedPreferences(KurekPrefs.PREFS_NAME, MODE_PRIVATE);
        long lastId = sp.getLong(KEY_LAST_ALERT_ID, 0L);

        Request req = new Request.Builder()
                .url("http://" + host + ":" + port + "/remote/alerts?since=" + lastId)
                .header("Authorization", "Bearer " + token)
                .get()
                .build();

        Call call = KurekHttp.alertClient().newCall(req);
        activeCall.set(call);
        try (Response res = call.execute()) {
            if (!res.isSuccessful()) {
                return false;
            }
            ResponseBody body = res.body();
            if (body == null) {
                return true;
            }
            JSONObject obj = new JSONObject(body.string());
            JSONArray alerts = obj.optJSONArray("alerts");
            if (alerts == null || alerts.length() == 0) {
                return true;
            }
            long maxId = lastId;
            JSONObject latest = null;
            for (int i = 0; i < alerts.length(); i++) {
                JSONObject item = alerts.optJSONObject(i);
                if (item == null) continue;
                long id = item.optLong("id", 0L);
                if (id > maxId) {
                    maxId = id;
                    latest = item;
                }
            }
            if (latest != null && running) {
                sp.edit().putLong(KEY_LAST_ALERT_ID, maxId).apply();
                byte[] jpegBytes = latest.optBoolean("has_snapshot", false)
                        ? fetchSnapshotBytes(host, port, token)
                        : null;
                Bitmap snapshot = null;
                if (jpegBytes != null && jpegBytes.length > 0) {
                    String label = latest.optString("label", "car");
                    saveSnapshotToDoorcam(jpegBytes, label);
                    snapshot = BitmapFactory.decodeByteArray(jpegBytes, 0, jpegBytes.length);
                }
                if (running) {
                    postAlertNotification(
                            maxId,
                            latest.optString("camera", "Entrance"),
                            latest.optString("message", "Vehicle detected."),
                            snapshot
                    );
                }
            }
            return true;
        } finally {
            activeCall.compareAndSet(call, null);
        }
    }

    @Nullable
    private byte[] fetchSnapshotBytes(String host, int port, String token) {
        if (!running) return null;
        Request req;
        try {
            req = new Request.Builder()
                    .url("http://" + host + ":" + port + "/remote/camera/snapshot")
                    .header("Authorization", "Bearer " + token)
                    .get()
                    .build();
        } catch (IllegalArgumentException e) {
            return null;
        }

        Call call = KurekHttp.alertClient().newCall(req);
        activeCall.set(call);
        try (Response res = call.execute()) {
            ResponseBody body = res.body();
            if (!res.isSuccessful() || body == null) {
                return null;
            }
            return body.bytes();
        } catch (Exception ignored) {
            return null;
        } finally {
            activeCall.compareAndSet(call, null);
        }
    }

    private void saveSnapshotToDoorcam(byte[] jpegBytes, String label) {
        String stamp = new SimpleDateFormat("yyyy-MM-dd_HH-mm-ss", Locale.US).format(new Date());
        String filename = stamp + "_" + label + ".jpg";
        try {
            ContentResolver cr = getContentResolver();
            ContentValues values = new ContentValues();
            values.put(MediaStore.Images.Media.DISPLAY_NAME, filename);
            values.put(MediaStore.Images.Media.MIME_TYPE, "image/jpeg");
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                values.put(
                        MediaStore.Images.Media.RELATIVE_PATH,
                        Environment.DIRECTORY_PICTURES + "/doorcam"
                );
                values.put(MediaStore.Images.Media.IS_PENDING, 1);
            }
            Uri uri = cr.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
            if (uri == null) return;
            try (OutputStream os = cr.openOutputStream(uri)) {
                if (os != null) {
                    os.write(jpegBytes);
                }
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                ContentValues done = new ContentValues();
                done.put(MediaStore.Images.Media.IS_PENDING, 0);
                cr.update(uri, done, null, null);
            }
        } catch (Exception ignored) {
            // Never fail the notification if gallery storage is temporarily unavailable.
        }
    }

    private void postAlertNotification(long id, String camera, String message, @Nullable Bitmap snap) {
        Intent openIntent = new Intent(this, MainActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        int reqCode = (int) (id % 100000L);
        PendingIntent pi = PendingIntent.getActivity(
                this, reqCode, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        NotificationCompat.Builder b = new NotificationCompat.Builder(this, CHANNEL_ALERTS)
                .setSmallIcon(R.drawable.ic_mic)
                .setContentTitle("Kurek - " + camera)
                .setContentText(message)
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setCategory(NotificationCompat.CATEGORY_ALARM)
                .setAutoCancel(true)
                .setContentIntent(pi);
        if (snap != null) {
            b.setLargeIcon(snap);
            b.setStyle(new NotificationCompat.BigPictureStyle()
                    .bigPicture(snap)
                    .bigLargeIcon((Bitmap) null));
        }
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.notify(ALERT_NOTIFICATION_BASE + (int) (id % 20L), b.build());
        }
    }

    private Notification buildMonitorNotification() {
        Intent openIntent = new Intent(this, MainActivity.class)
                .setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent pi = PendingIntent.getActivity(
                this, 0, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );
        return new NotificationCompat.Builder(this, CHANNEL_MONITOR)
                .setSmallIcon(R.drawable.ic_mic)
                .setContentTitle("Kurek alerts active")
                .setContentText("Watching entrance camera over Tailscale")
                .setPriority(NotificationCompat.PRIORITY_MIN)
                .setSilent(true)
                .setOngoing(true)
                .setContentIntent(pi)
                .build();
    }

    private void ensureChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return;
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (nm == null) return;
        NotificationChannel mon = new NotificationChannel(
                CHANNEL_MONITOR, "Kurek Monitor", NotificationManager.IMPORTANCE_MIN
        );
        mon.setShowBadge(false);
        nm.createNotificationChannel(mon);

        NotificationChannel alerts = new NotificationChannel(
                CHANNEL_ALERTS, "Kurek Camera Alerts", NotificationManager.IMPORTANCE_HIGH
        );
        alerts.enableVibration(true);
        nm.createNotificationChannel(alerts);
        nm.createNotificationChannel(new NotificationChannel(
                CHANNEL_EVENTS, "Kurek reminders and events", NotificationManager.IMPORTANCE_DEFAULT));
    }

    @Override
    public void onDestroy() {
        running = false;
        Call call = activeCall.getAndSet(null);
        if (call != null) {
            call.cancel();
        }
        synchronized (threadLock) {
            if (pollThread != null) {
                pollThread.interrupt();
                pollThread = null;
            }
        }
        super.onDestroy();
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
