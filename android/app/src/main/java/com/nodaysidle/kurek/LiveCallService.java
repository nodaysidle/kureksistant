package com.nodaysidle.kurek;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;

import androidx.annotation.Nullable;
import androidx.core.app.NotificationCompat;
import androidx.core.app.ServiceCompat;

import java.util.concurrent.CopyOnWriteArrayList;

/**
 * Owns the single live voice assistant session so it survives activity lifecycle changes
 * and can be controlled from MainActivity, the home-screen widget, or the notification.
 * Not exported; callers use explicit intents.
 */
public class LiveCallService extends Service {
    public enum State { IDLE, CONNECTING, LIVE }
    public enum VoicePhase { IDLE, LISTENING, THINKING, SPEAKING }
    public enum AudioRoute { SPEAKER, EARPIECE, BLUETOOTH }

    public interface Listener {
        void onStateChanged(State state);
        default void onPhaseChanged(VoicePhase phase) {}
        default void onAudioLevel(float level) {} // 0.0f..1.0f
        default void onMutedChanged(boolean muted) {}
        default void onRouteChanged(AudioRoute route) {}
        void onUserText(String text);
        void onKurekText(String text);
        void onTool(String description);
        void onError(String message);
    }

    public static final String ACTION_START = "com.nodaysidle.kurek.action.LIVE_START";
    public static final String ACTION_STOP = "com.nodaysidle.kurek.action.LIVE_STOP";
    public static final String ACTION_TOGGLE_MUTE = "com.nodaysidle.kurek.action.LIVE_TOGGLE_MUTE";
    public static final String ACTION_CYCLE_ROUTE = "com.nodaysidle.kurek.action.LIVE_CYCLE_ROUTE";
    public static final String ACTION_INTERRUPT = "com.nodaysidle.kurek.action.LIVE_INTERRUPT";

    static final String PREFS_NAME = KurekPrefs.PREFS_NAME;
    private static final String CHANNEL_ID = "live_call";
    private static final int NOTIFICATION_ID = 1;
    private static final int NOTIFICATION_ACCENT_COLOR = 0xFF88D096;

    private static final CopyOnWriteArrayList<Listener> LISTENERS = new CopyOnWriteArrayList<>();
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static volatile State state = State.IDLE;
    private static volatile VoicePhase phase = VoicePhase.IDLE;
    private static volatile boolean muted = false;
    private static volatile AudioRoute audioRoute = AudioRoute.SPEAKER;
    private static volatile long liveBaseRealtime;
    private static volatile long liveStartWallMs;

    private LiveVoiceSession session;

    public static State getState() {
        return state;
    }

    public static VoicePhase getPhase() {
        return phase;
    }

    public static boolean isMuted() {
        return muted;
    }

    public static AudioRoute getAudioRoute() {
        return audioRoute;
    }

    /** SystemClock.elapsedRealtime() when the voice session went live, for Chronometer bases. */
    public static long getLiveBase() {
        return liveBaseRealtime;
    }

    public static void addListener(Listener l) {
        LISTENERS.addIfAbsent(l);
    }

    public static void removeListener(Listener l) {
        LISTENERS.remove(l);
    }

    public static boolean isConfigured(Context context) {
        return KurekPrefs.isConfigured(context);
    }

    public static Intent startIntent(Context context) {
        return new Intent(context, LiveCallService.class).setAction(ACTION_START);
    }

    public static Intent stopIntent(Context context) {
        return new Intent(context, LiveCallService.class).setAction(ACTION_STOP);
    }

    public static Intent toggleMuteIntent(Context context) {
        return new Intent(context, LiveCallService.class).setAction(ACTION_TOGGLE_MUTE);
    }

    public static Intent cycleRouteIntent(Context context) {
        return new Intent(context, LiveCallService.class).setAction(ACTION_CYCLE_ROUTE);
    }

    public static Intent interruptIntent(Context context) {
        return new Intent(context, LiveCallService.class).setAction(ACTION_INTERRUPT);
    }

    private static void setState(Context context, State next) {
        state = next;
        if (next == State.LIVE) {
            liveBaseRealtime = SystemClock.elapsedRealtime();
            liveStartWallMs = System.currentTimeMillis();
        } else {
            liveStartWallMs = 0L;
        }
        KurekLiveWidget.updateAll(context);
        for (Listener l : LISTENERS) {
            l.onStateChanged(next);
        }
    }

    private static void setPhase(VoicePhase next) {
        phase = next;
        for (Listener l : LISTENERS) {
            l.onPhaseChanged(next);
        }
    }

    private static void setMutedState(boolean next) {
        muted = next;
        for (Listener l : LISTENERS) {
            l.onMutedChanged(next);
        }
    }

    private static void setAudioRouteState(AudioRoute next) {
        audioRoute = next;
        for (Listener l : LISTENERS) {
            l.onRouteChanged(next);
        }
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : null;
        if (ACTION_STOP.equals(action)) {
            if (session != null) {
                session.stop();
            } else {
                finishCall();
            }
            return START_NOT_STICKY;
        }
        if (ACTION_TOGGLE_MUTE.equals(action)) {
            if (session != null) {
                session.toggleMute();
            } else {
                stopSelf();
            }
            return START_NOT_STICKY;
        }
        if (ACTION_CYCLE_ROUTE.equals(action)) {
            if (session != null) {
                session.cycleAudioRoute();
            } else {
                stopSelf();
            }
            return START_NOT_STICKY;
        }
        if (ACTION_INTERRUPT.equals(action)) {
            if (session != null) {
                session.interrupt();
            } else {
                stopSelf();
            }
            return START_NOT_STICKY;
        }

        // startForegroundService() requires startForeground() promptly, so promote first.
        ServiceCompat.startForeground(this, NOTIFICATION_ID, buildNotification(),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE);
        if (!ACTION_START.equals(action) || session != null) {
            if (session == null) {
                finishCall();
            }
            return START_NOT_STICKY;
        }

        if (!KurekPrefs.isConfigured(this)) {
            finishCall();
            return START_NOT_STICKY;
        }

        String host = KurekPrefs.getHost(this);
        int livePort = KurekPrefs.getPort(this) + 1; // Daemon live voice WebSocket listens on HTTP port + 1.
        String token = KurekPrefs.getToken(this);

        setMutedState(false);
        setAudioRouteState(AudioRoute.SPEAKER);
        setPhase(VoicePhase.IDLE);
        setState(this, State.CONNECTING);

        session = new LiveVoiceSession(this, new LiveVoiceSession.Listener() {
            @Override
            public void onLive() {
                setState(LiveCallService.this, State.LIVE);
                updateNotification();
            }

            @Override
            public void onPhaseChanged(VoicePhase nextPhase) {
                setPhase(nextPhase);
            }

            @Override
            public void onAudioLevel(float level) {
                for (Listener l : LISTENERS) {
                    l.onAudioLevel(level);
                }
            }

            @Override
            public void onMutedChanged(boolean isMutedNow) {
                setMutedState(isMutedNow);
                updateNotification();
            }

            @Override
            public void onRouteChanged(AudioRoute route) {
                setAudioRouteState(route);
            }

            @Override
            public void onUserText(String text) {
                for (Listener l : LISTENERS) {
                    l.onUserText(text);
                }
            }

            @Override
            public void onKurekText(String text) {
                for (Listener l : LISTENERS) {
                    l.onKurekText(text);
                }
            }

            @Override
            public void onTool(String description) {
                for (Listener l : LISTENERS) {
                    l.onTool(description);
                }
            }

            @Override
            public void onError(String message) {
                for (Listener l : LISTENERS) {
                    l.onError(message);
                }
            }

            @Override
            public void onClosed() {
                session = null;
                finishCall();
            }
        });
        session.start(host, livePort, token);
        return START_NOT_STICKY;
    }

    private void finishCall() {
        setMutedState(false);
        setAudioRouteState(AudioRoute.SPEAKER);
        setPhase(VoicePhase.IDLE);
        setState(this, State.IDLE);
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE);
        stopSelf();
    }

    private void updateNotification() {
        if (state == State.IDLE) {
            return;
        }
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.notify(NOTIFICATION_ID, buildNotification());
        }
    }

    private Notification buildNotification() {
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.createNotificationChannel(new NotificationChannel(
                    CHANNEL_ID,
                    "Kurek Voice",
                    NotificationManager.IMPORTANCE_LOW
            ));
        }
        PendingIntent open = PendingIntent.getActivity(
                this,
                0,
                new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
        );
        PendingIntent muteToggle = PendingIntent.getService(
                this,
                2,
                toggleMuteIntent(this),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
        );
        PendingIntent end = PendingIntent.getService(
                this,
                1,
                stopIntent(this),
                PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT
        );
        boolean isLive = (state == State.LIVE && liveStartWallMs > 0L);
        return new NotificationCompat.Builder(this, CHANNEL_ID)
                .setSmallIcon(R.drawable.ic_mic)
                .setColor(NOTIFICATION_ACCENT_COLOR)
                .setContentTitle("Kurek voice active")
                .setUsesChronometer(isLive)
                .setWhen(isLive ? liveStartWallMs : System.currentTimeMillis())
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setCategory(NotificationCompat.CATEGORY_SERVICE)
                .setContentIntent(open)
                .addAction(0, muted ? "Unmute" : "Mute", muteToggle)
                .addAction(0, "End", end)
                .build();
    }

    @Override
    public void onDestroy() {
        LiveVoiceSession s = session;
        session = null;
        if (s != null) {
            s.stop();
        }
        if (state != State.IDLE) {
            MAIN.post(() -> {
                setMutedState(false);
                setAudioRouteState(AudioRoute.SPEAKER);
                setPhase(VoicePhase.IDLE);
                setState(getApplicationContext(), State.IDLE);
            });
        }
        super.onDestroy();
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
