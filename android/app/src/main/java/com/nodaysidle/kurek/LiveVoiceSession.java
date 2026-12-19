package com.nodaysidle.kurek;

import android.annotation.SuppressLint;
import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioDeviceInfo;
import android.media.AudioFocusRequest;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioRecord;
import android.media.AudioTrack;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.AutomaticGainControl;
import android.media.audiofx.NoiseSuppressor;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.PowerManager;
import android.os.Process;
import android.os.SystemClock;
import android.util.Log;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;

import org.json.JSONObject;

import java.util.List;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

import okhttp3.Request;
import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;
import okio.ByteString;

/**
 * Full-duplex live voice over the Kurek daemon's /live WebSocket:
 * mic PCM16 16 kHz up (20 ms = 640 B), speaker PCM16 24 kHz down.
 *
 * Defaults to MODE_NORMAL + USAGE_ASSISTANT (fallback USAGE_MEDIA) + AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
 * so playback runs loud on phone stereo speakers and car A2DP Bluetooth without triggering
 * narrowband HFP phone-call mode, while keeping VOICE_COMMUNICATION mic + hardware AEC/NS/AGC.
 */
public class LiveVoiceSession {
    private static final String TAG = "LiveVoiceSession";

    public interface Listener {
        void onLive();
        void onPhaseChanged(LiveCallService.VoicePhase phase);
        void onAudioLevel(float level);
        void onMutedChanged(boolean muted);
        void onRouteChanged(LiveCallService.AudioRoute route);
        void onUserText(String text);
        void onKurekText(String text);
        void onTool(String description);
        void onError(String message);
        void onClosed();
    }

    private static final int IN_RATE = 16000;
    private static final int OUT_RATE = 24000;
    private static final int CHUNK_BYTES = IN_RATE * 2 / 50; // 20 ms = 640 B
    private static final int PLAYBACK_QUEUE_CAPACITY = 64;   // ~2.5 s bounded buffer
    private static final long LEVEL_EMIT_INTERVAL_MS = 66L;  // ~15 Hz UI metering
    private static final int SILENCE_PEAK_THRESHOLD = 24;    // ~ -63 dBFS pure digital silence
    private static final int SILENCE_HANGOVER_FRAMES = 40;   // 800 ms at 20 ms/frame
    private static final long WAKELOCK_TIMEOUT_MS = 4L * 60L * 60L * 1000L;

    private final Context context;
    private final Listener listener;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final LinkedBlockingQueue<byte[]> playbackQueue = new LinkedBlockingQueue<>(PLAYBACK_QUEUE_CAPACITY);
    private final Object audioLock = new Object();
    private final Object trackStateLock = new Object();
    private final AtomicInteger flushGen = new AtomicInteger(0);
    private final AtomicBoolean stopScheduled = new AtomicBoolean(false);

    private volatile WebSocket ws;
    private AudioRecord recorder;
    private AudioTrack track;
    private AcousticEchoCanceler aec;
    private NoiseSuppressor noiseSuppressor;
    private AutomaticGainControl agc;
    private AudioFocusRequest audioFocusRequest;
    private PowerManager.WakeLock wakeLock;
    private Thread micThread;
    private Thread playbackThread;

    private volatile boolean running = false;
    private volatile boolean stopped = false;
    private volatile boolean muted = false;
    private volatile LiveCallService.VoicePhase currentPhase = LiveCallService.VoicePhase.IDLE;
    private volatile LiveCallService.AudioRoute currentRoute = LiveCallService.AudioRoute.SPEAKER;
    private int savedAudioMode = AudioManager.MODE_NORMAL;
    private boolean audioStarted = false;

    public LiveVoiceSession(Context context, Listener listener) {
        this.context = context.getApplicationContext();
        this.listener = listener;
    }

    public boolean isMuted() {
        return muted;
    }

    public LiveCallService.VoicePhase getPhase() {
        return currentPhase;
    }

    public LiveCallService.AudioRoute getAudioRoute() {
        return currentRoute;
    }

    public void setMuted(boolean mute) {
        this.muted = mute;
        if (mute) {
            main.post(() -> listener.onAudioLevel(0.0f));
        }
        main.post(() -> listener.onMutedChanged(mute));
    }

    public boolean toggleMute() {
        boolean next = !muted;
        setMuted(next);
        return next;
    }

    public LiveCallService.AudioRoute cycleAudioRoute() {
        if (stopped) {
            return currentRoute;
        }
        synchronized (audioLock) {
            if (stopped) {
                return currentRoute;
            }
            AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
            boolean hasBluetooth = am != null && hasBluetoothOutput(am);
            LiveCallService.AudioRoute next;
            switch (currentRoute) {
                case SPEAKER:
                    next = hasBluetooth ? LiveCallService.AudioRoute.BLUETOOTH : LiveCallService.AudioRoute.EARPIECE;
                    break;
                case BLUETOOTH:
                    next = LiveCallService.AudioRoute.EARPIECE;
                    break;
                case EARPIECE:
                default:
                    next = LiveCallService.AudioRoute.SPEAKER;
                    break;
            }
            applyAudioRoute(am, next, true);
            return next;
        }
    }

    public void interrupt() {
        flushPlayback();
        WebSocket socket = ws;
        if (socket != null) {
            try {
                socket.send("{\"type\":\"barge_in\"}");
            } catch (Exception ignored) {
            }
        }
        setPhase(LiveCallService.VoicePhase.LISTENING);
    }

    public void start(String host, int port, String token) {
        if (host == null || host.trim().isEmpty()) {
            main.post(() -> listener.onError("Server host is not configured."));
            main.post(listener::onClosed);
            return;
        }
        Request req;
        try {
            req = new Request.Builder()
                    .url("ws://" + host.trim() + ":" + port + "/live")
                    .header("Authorization", "Bearer " + (token != null ? token.trim() : ""))
                    .build();
        } catch (IllegalArgumentException e) {
            main.post(() -> listener.onError("Invalid live voice URL: " + e.getMessage()));
            main.post(listener::onClosed);
            return;
        }

        acquireWakeLock();

        ws = KurekHttp.webSocketClient().newWebSocket(req, new WebSocketListener() {
            @Override
            public void onMessage(@NonNull WebSocket webSocket, @NonNull String text) {
                if (stopped) return;
                handleEvent(text);
            }

            @Override
            public void onMessage(@NonNull WebSocket webSocket, @NonNull ByteString bytes) {
                if (stopped || !running) {
                    return;
                }
                byte[] pcm = bytes.toByteArray();
                if (pcm.length == 0) {
                    return;
                }
                // Non-blocking enqueue so OkHttp's reader thread never stalls on AudioTrack.write().
                if (!playbackQueue.offer(pcm)) {
                    playbackQueue.poll();
                    playbackQueue.offer(pcm);
                }
            }

            @Override
            public void onFailure(@NonNull WebSocket webSocket, @NonNull Throwable t, @Nullable Response response) {
                if (stopped) {
                    return;
                }
                int code = response != null ? response.code() : 0;
                String why;
                if (code == 401) {
                    why = "Token rejected (401)";
                } else if (code == 403) {
                    why = "Live voice connection forbidden (403)";
                } else if (code == 404) {
                    why = "Live voice is off on the PC (set KUREK_LIVE_VOICE=1)";
                } else {
                    why = "Can't reach live voice: " + t.getMessage();
                }
                main.post(() -> listener.onError(why));
                stop();
            }

            @Override
            public void onClosed(@NonNull WebSocket webSocket, int code, @NonNull String reason) {
                stop();
            }
        });
    }

    private void handleEvent(String text) {
        try {
            JSONObject ev = new JSONObject(text);
            switch (ev.optString("type")) {
                case "session.updated":
                    if (startAudio()) {
                        setPhase(LiveCallService.VoicePhase.LISTENING);
                        main.post(listener::onLive);
                    }
                    break;
                case "kurek.state": {
                    String st = ev.optString("state", "");
                    if ("listening".equals(st)) {
                        setPhase(LiveCallService.VoicePhase.LISTENING);
                    } else if ("thinking".equals(st)) {
                        setPhase(LiveCallService.VoicePhase.THINKING);
                    } else if ("speaking".equals(st)) {
                        setPhase(LiveCallService.VoicePhase.SPEAKING);
                    }
                    break;
                }
                case "input_audio_buffer.speech_started":
                    // Instant barge-in: drop queued audio and flush the AudioTrack buffer immediately.
                    flushPlayback();
                    setPhase(LiveCallService.VoicePhase.LISTENING);
                    break;
                case "conversation.item.input_audio_transcription.completed": {
                    String s = ev.optString("transcript").trim();
                    if (!s.isEmpty()) {
                        main.post(() -> listener.onUserText(s));
                    }
                    break;
                }
                case "response.output_audio_transcript.done": {
                    String s = ev.optString("transcript").trim();
                    if (!s.isEmpty()) {
                        main.post(() -> listener.onKurekText(s));
                    }
                    break;
                }
                case "kurek.tool": {
                    String desc = ev.optString("description", "").trim();
                    if (desc.isEmpty()) {
                        JSONObject args = ev.optJSONObject("arguments");
                        String action = args != null ? args.optString("action") : "";
                        String name = ev.optString("name", "");
                        desc = action.isEmpty() ? name : name + " " + action;
                    }
                    final String finalDesc = desc;
                    if (!finalDesc.isEmpty()) {
                        main.post(() -> listener.onTool(finalDesc));
                    }
                    break;
                }
                case "error": {
                    JSONObject err = ev.optJSONObject("error");
                    String msg = err != null ? err.optString("message", text) : text;
                    main.post(() -> listener.onError(msg));
                    break;
                }
                default:
                    break;
            }
        } catch (Exception ignored) {
            // Malformed event: skip it so audio keeps flowing.
        }
    }

    private void setPhase(LiveCallService.VoicePhase phase) {
        if (currentPhase == phase) {
            return;
        }
        currentPhase = phase;
        main.post(() -> listener.onPhaseChanged(phase));
    }

    private void flushPlayback() {
        flushGen.incrementAndGet();
        playbackQueue.clear();
        synchronized (trackStateLock) {
            AudioTrack t = track;
            if (t != null && t.getState() == AudioTrack.STATE_INITIALIZED) {
                try {
                    t.pause();
                    t.flush();
                    t.play();
                } catch (IllegalStateException ignored) {
                }
            }
        }
    }

    @SuppressLint("MissingPermission") // caller checks RECORD_AUDIO before start()
    private boolean startAudio() {
        synchronized (audioLock) {
            if (stopped || ws == null) {
                return false;
            }
            if (running) {
                return true;
            }
            AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
            AudioAttributes playbackAttrs = buildAssistantAttributes();
            if (am != null) {
                savedAudioMode = am.getMode();
                requestAssistantAudioFocus(am, playbackAttrs);
            }

            int outMin = AudioTrack.getMinBufferSize(
                    OUT_RATE,
                    AudioFormat.CHANNEL_OUT_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
            );
            if (outMin <= 0) {
                outMin = 4800;
            }
            // Tight ~100 ms buffer (4800..9600 B at 24 kHz PCM16) without going below device outMin.
            int outBufBytes = Math.max(outMin, Math.min(Math.max(outMin, 4800), 9600));
            AudioFormat outFormat = new AudioFormat.Builder()
                    .setSampleRate(OUT_RATE)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build();

            track = createLowLatencyTrack(playbackAttrs, outFormat, outBufBytes);
            if (track == null || track.getState() != AudioTrack.STATE_INITIALIZED) {
                main.post(() -> listener.onError("Audio output initialization failed."));
                stop();
                return false;
            }

            // Default to SPEAKER in MODE_NORMAL so phone stereo speakers and car A2DP play loud.
            applyAudioRoute(am, LiveCallService.AudioRoute.SPEAKER, false);
            track.play();

            int inMin = AudioRecord.getMinBufferSize(
                    IN_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT
            );
            if (inMin <= 0) {
                inMin = CHUNK_BYTES * 4;
            }
            recorder = new AudioRecord(
                    MediaRecorder.AudioSource.VOICE_COMMUNICATION,
                    IN_RATE,
                    AudioFormat.CHANNEL_IN_MONO,
                    AudioFormat.ENCODING_PCM_16BIT,
                    Math.max(inMin, CHUNK_BYTES * 4)
            );
            if (recorder.getState() != AudioRecord.STATE_INITIALIZED) {
                main.post(() -> listener.onError("Microphone initialization failed."));
                stop();
                return false;
            }

            int audioSessionId = recorder.getAudioSessionId();
            attachHardwareAudioFx(audioSessionId);

            recorder.startRecording();
            audioStarted = true;
            running = true;

            playbackThread = new Thread(this::playbackLoop, "kurek-live-playback");
            playbackThread.start();

            micThread = new Thread(this::micLoop, "kurek-live-mic");
            micThread.start();
            return true;
        }
    }

    private AudioTrack createLowLatencyTrack(AudioAttributes attrs, AudioFormat format, int bufBytes) {
        try {
            return new AudioTrack.Builder()
                    .setAudioAttributes(attrs)
                    .setAudioFormat(format)
                    .setBufferSizeInBytes(bufBytes)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY)
                    .build();
        } catch (Exception e) {
            Log.w(TAG, "Low-latency AudioTrack unsupported; falling back to default mode", e);
            return new AudioTrack.Builder()
                    .setAudioAttributes(attrs)
                    .setAudioFormat(format)
                    .setBufferSizeInBytes(bufBytes)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build();
        }
    }

    private static AudioAttributes buildAssistantAttributes() {
        try {
            return new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_ASSISTANT)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build();
        } catch (IllegalArgumentException ignored) {
            return new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build();
        }
    }

    private void requestAssistantAudioFocus(AudioManager am, AudioAttributes attrs) {
        try {
            audioFocusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                    .setAudioAttributes(attrs)
                    .setWillPauseWhenDucked(false)
                    .setOnAudioFocusChangeListener(focusChange -> {
                        if (focusChange == AudioManager.AUDIOFOCUS_LOSS) {
                            stop();
                        }
                    })
                    .build();
            am.requestAudioFocus(audioFocusRequest);
        } catch (Exception e) {
            Log.w(TAG, "AudioFocus request failed", e);
        }
    }

    private void attachHardwareAudioFx(int sessionId) {
        try {
            if (AcousticEchoCanceler.isAvailable()) {
                aec = AcousticEchoCanceler.create(sessionId);
                if (aec != null) {
                    aec.setEnabled(true);
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "AEC unavailable", e);
        }
        try {
            if (NoiseSuppressor.isAvailable()) {
                noiseSuppressor = NoiseSuppressor.create(sessionId);
                if (noiseSuppressor != null) {
                    noiseSuppressor.setEnabled(true);
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "NoiseSuppressor unavailable", e);
        }
        try {
            if (AutomaticGainControl.isAvailable()) {
                agc = AutomaticGainControl.create(sessionId);
                if (agc != null) {
                    agc.setEnabled(true);
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "AGC unavailable", e);
        }
    }

    private void playbackLoop() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
        while (running) {
            byte[] pcm;
            try {
                pcm = playbackQueue.take();
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                break;
            }
            if (!running) {
                break;
            }
            int genBefore = flushGen.get();
            AudioTrack t = track;
            if (t == null) {
                continue;
            }
            try {
                if (genBefore == flushGen.get()) {
                    t.write(pcm, 0, pcm.length, AudioTrack.WRITE_BLOCKING);
                }
            } catch (IllegalStateException ignored) {
                if (!running) {
                    break;
                }
            }
        }
    }

    private void micLoop() {
        Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
        byte[] buf = new byte[CHUNK_BYTES];
        long lastLevelEmitMs = 0L;
        int consecutiveSilentFrames = 0;
        boolean emittedMutedZero = false;

        while (running) {
            AudioRecord rec = recorder;
            if (rec == null) {
                break;
            }
            int n;
            try {
                n = rec.read(buf, 0, buf.length);
            } catch (IllegalStateException ignored) {
                break;
            }
            if (n <= 0 || !running) {
                continue;
            }

            if (muted) {
                consecutiveSilentFrames = SILENCE_HANGOVER_FRAMES;
                if (!emittedMutedZero) {
                    emittedMutedZero = true;
                    main.post(() -> listener.onAudioLevel(0.0f));
                }
                continue;
            }
            emittedMutedZero = false;

            // Single-pass RMS and peak calculation over little-endian 16-bit PCM samples.
            int sampleCount = n / 2;
            long sumSq = 0L;
            int peakAbs = 0;
            for (int i = 0; i + 1 < n; i += 2) {
                int sample = (buf[i] & 0xFF) | (buf[i + 1] << 8);
                int abs = sample < 0 ? -sample : sample;
                if (abs > peakAbs) {
                    peakAbs = abs;
                }
                sumSq += (long) sample * (long) sample;
            }

            long now = SystemClock.elapsedRealtime();
            if (now - lastLevelEmitMs >= LEVEL_EMIT_INTERVAL_MS) {
                lastLevelEmitMs = now;
                float level = computeNormalizedLevel(sumSq, sampleCount);
                main.post(() -> listener.onAudioLevel(level));
            }

            // Silence gating: skip pure digital silence after 800 ms hangover while idle/listening,
            // always transmitting immediately on speech onset or during active turns.
            boolean pureDigitalSilence = peakAbs < SILENCE_PEAK_THRESHOLD;
            if (pureDigitalSilence) {
                if (consecutiveSilentFrames < SILENCE_HANGOVER_FRAMES) {
                    consecutiveSilentFrames++;
                }
            } else {
                consecutiveSilentFrames = 0;
            }

            if (pureDigitalSilence
                    && consecutiveSilentFrames >= SILENCE_HANGOVER_FRAMES
                    && currentPhase == LiveCallService.VoicePhase.LISTENING) {
                continue;
            }

            WebSocket socket = ws;
            if (socket != null) {
                socket.send(ByteString.of(buf, 0, n));
            }
        }
    }

    private static float computeNormalizedLevel(long sumSq, int sampleCount) {
        if (sampleCount <= 0 || sumSq <= 0L) {
            return 0.0f;
        }
        double rms = Math.sqrt((double) sumSq / (double) sampleCount) / 32768.0;
        if (rms <= 1e-6) {
            return 0.0f;
        }
        // Map -55 dBFS .. -10 dBFS smoothly onto 0.0 .. 1.0 for responsive voice metering.
        double db = 20.0 * Math.log10(rms);
        float norm = (float) ((db + 55.0) / 45.0);
        if (norm < 0.0f) return 0.0f;
        if (norm > 1.0f) return 1.0f;
        return norm;
    }

    @SuppressWarnings("deprecation")
    private void applyAudioRoute(@Nullable AudioManager am, LiveCallService.AudioRoute route, boolean userInitiated) {
        currentRoute = route;
        if (am != null) {
            try {
                switch (route) {
                    case SPEAKER:
                        am.setMode(AudioManager.MODE_NORMAL);
                        clearCommunicationRouting(am);
                        AudioTrack spTrack = track;
                        if (spTrack != null) {
                            // On startup, leave preferred device null so car A2DP Bluetooth or phone
                            // stereo loudspeakers work naturally; if user explicitly toggled from BT
                            // to Speaker, prefer the built-in speaker.
                            if (userInitiated && hasBluetoothOutput(am)) {
                                spTrack.setPreferredDevice(findOutputDevice(am, AudioDeviceInfo.TYPE_BUILTIN_SPEAKER));
                            } else {
                                spTrack.setPreferredDevice(null);
                            }
                        }
                        break;

                    case BLUETOOTH: {
                        // Prefer A2DP / BLE media audio in MODE_NORMAL so car head units stay in
                        // loud stereo media mode and never trigger narrowband HFP phone-call UI.
                        AudioDeviceInfo btMedia = findBluetoothMediaOutput(am);
                        if (btMedia != null) {
                            am.setMode(AudioManager.MODE_NORMAL);
                            clearCommunicationRouting(am);
                            AudioTrack btTrack = track;
                            if (btTrack != null) {
                                btTrack.setPreferredDevice(btMedia);
                            }
                        } else {
                            // Fallback only if a SCO-only headset is connected with no A2DP profile.
                            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                                AudioDeviceInfo sco = findCommunicationDevice(am, AudioDeviceInfo.TYPE_BLUETOOTH_SCO);
                                if (sco != null) {
                                    am.setMode(AudioManager.MODE_IN_COMMUNICATION);
                                    am.setCommunicationDevice(sco);
                                }
                            } else {
                                am.setMode(AudioManager.MODE_IN_COMMUNICATION);
                                am.startBluetoothSco();
                                am.setBluetoothScoOn(true);
                                am.setSpeakerphoneOn(false);
                            }
                            AudioTrack btTrack = track;
                            if (btTrack != null) {
                                btTrack.setPreferredDevice(null);
                            }
                        }
                        break;
                    }

                    case EARPIECE: {
                        // Never auto-selected; only engaged when explicitly tapped by the user.
                        am.setMode(AudioManager.MODE_IN_COMMUNICATION);
                        AudioDeviceInfo earpiece = findOutputDevice(am, AudioDeviceInfo.TYPE_BUILTIN_EARPIECE);
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                            AudioDeviceInfo commEarpiece = findCommunicationDevice(am, AudioDeviceInfo.TYPE_BUILTIN_EARPIECE);
                            if (commEarpiece != null) {
                                am.setCommunicationDevice(commEarpiece);
                            }
                        } else {
                            am.stopBluetoothSco();
                            am.setBluetoothScoOn(false);
                            am.setSpeakerphoneOn(false);
                        }
                        AudioTrack earTrack = track;
                        if (earTrack != null) {
                            earTrack.setPreferredDevice(earpiece);
                        }
                        break;
                    }
                }
            } catch (Exception e) {
                Log.w(TAG, "Failed to apply audio route " + route, e);
            }
        }
        main.post(() -> listener.onRouteChanged(route));
    }

    @SuppressWarnings("deprecation")
    private static void clearCommunicationRouting(AudioManager am) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            am.clearCommunicationDevice();
        } else {
            try {
                am.stopBluetoothSco();
                am.setBluetoothScoOn(false);
                am.setSpeakerphoneOn(false);
            } catch (Exception ignored) {
            }
        }
    }

    private static boolean hasBluetoothOutput(AudioManager am) {
        if (findBluetoothMediaOutput(am) != null) {
            return true;
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return findCommunicationDevice(am, AudioDeviceInfo.TYPE_BLUETOOTH_SCO) != null;
        }
        return findOutputDevice(am, AudioDeviceInfo.TYPE_BLUETOOTH_SCO) != null;
    }

    @Nullable
    private static AudioDeviceInfo findBluetoothMediaOutput(AudioManager am) {
        AudioDeviceInfo[] outputs = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS);
        for (AudioDeviceInfo dev : outputs) {
            int type = dev.getType();
            if (type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP) {
                return dev;
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S
                    && (type == AudioDeviceInfo.TYPE_BLE_HEADSET || type == AudioDeviceInfo.TYPE_BLE_SPEAKER)) {
                return dev;
            }
        }
        return null;
    }

    @Nullable
    private static AudioDeviceInfo findOutputDevice(AudioManager am, int targetType) {
        AudioDeviceInfo[] outputs = am.getDevices(AudioManager.GET_DEVICES_OUTPUTS);
        for (AudioDeviceInfo dev : outputs) {
            if (dev.getType() == targetType) {
                return dev;
            }
        }
        return null;
    }

    @Nullable
    private static AudioDeviceInfo findCommunicationDevice(AudioManager am, int targetType) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.S) {
            return null;
        }
        List<AudioDeviceInfo> devices = am.getAvailableCommunicationDevices();
        for (AudioDeviceInfo dev : devices) {
            if (dev.getType() == targetType) {
                return dev;
            }
        }
        return null;
    }

    private synchronized void acquireWakeLock() {
        try {
            if (wakeLock == null) {
                PowerManager pm = (PowerManager) context.getSystemService(Context.POWER_SERVICE);
                if (pm != null) {
                    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "kurek:live_voice");
                    wakeLock.setReferenceCounted(false);
                }
            }
            if (wakeLock != null && !wakeLock.isHeld()) {
                wakeLock.acquire(WAKELOCK_TIMEOUT_MS);
            }
        } catch (Exception e) {
            Log.w(TAG, "Failed to acquire WakeLock", e);
        }
    }

    private synchronized void releaseWakeLock() {
        if (wakeLock != null) {
            try {
                if (wakeLock.isHeld()) {
                    wakeLock.release();
                }
            } catch (Exception ignored) {
            }
            wakeLock = null;
        }
    }

    /**
     * Non-blocking stop safe to invoke on the main thread. Signals termination immediately
     * and performs audio hardware teardown and thread joins on a dedicated background thread.
     */
    public void stop() {
        stopped = true;
        running = false;
        playbackQueue.clear();
        if (!stopScheduled.compareAndSet(false, true)) {
            return;
        }
        Thread teardown = new Thread(this::teardownBlocking, "kurek-live-stop");
        teardown.setDaemon(true);
        teardown.start();
    }

    private void teardownBlocking() {
        boolean wasActive;
        synchronized (audioLock) {
            wasActive = ws != null || audioStarted;
            running = false;
            playbackQueue.clear();

            WebSocket socket = ws;
            ws = null;
            if (socket != null) {
                try {
                    socket.close(1000, "bye");
                } catch (Exception ignored) {
                }
            }

            // Stop recorder and track BEFORE joining threads so blocking native read()/write()
            // calls unblock immediately instead of waiting for join timeouts.
            if (recorder != null) {
                try {
                    if (recorder.getRecordingState() == AudioRecord.RECORDSTATE_RECORDING) {
                        recorder.stop();
                    }
                } catch (Exception ignored) {
                }
            }

            synchronized (trackStateLock) {
                if (track != null) {
                    try {
                        track.pause();
                        track.flush();
                        track.stop();
                    } catch (Exception ignored) {
                    }
                }
            }

            if (playbackThread != null) {
                playbackThread.interrupt();
                try {
                    playbackThread.join(350);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                }
                playbackThread = null;
            }

            if (micThread != null) {
                micThread.interrupt();
                try {
                    micThread.join(350);
                } catch (InterruptedException ignored) {
                    Thread.currentThread().interrupt();
                }
                micThread = null;
            }

            if (recorder != null) {
                try {
                    recorder.release();
                } catch (Exception ignored) {
                }
                recorder = null;
            }

            if (aec != null) {
                try {
                    aec.release();
                } catch (Exception ignored) {
                }
                aec = null;
            }
            if (noiseSuppressor != null) {
                try {
                    noiseSuppressor.release();
                } catch (Exception ignored) {
                }
                noiseSuppressor = null;
            }
            if (agc != null) {
                try {
                    agc.release();
                } catch (Exception ignored) {
                }
                agc = null;
            }

            synchronized (trackStateLock) {
                if (track != null) {
                    try {
                        track.setPreferredDevice(null);
                    } catch (Exception ignored) {
                    }
                    try {
                        track.release();
                    } catch (Exception ignored) {
                    }
                    track = null;
                }
            }

            AudioManager am = (AudioManager) context.getSystemService(Context.AUDIO_SERVICE);
            if (am != null) {
                if (audioFocusRequest != null) {
                    try {
                        am.abandonAudioFocusRequest(audioFocusRequest);
                    } catch (Exception ignored) {
                    }
                    audioFocusRequest = null;
                }
                if (audioStarted) {
                    clearCommunicationRouting(am);
                    try {
                        am.setMode(savedAudioMode);
                    } catch (Exception ignored) {
                    }
                }
            }
            audioStarted = false;

            releaseWakeLock();

            currentPhase = LiveCallService.VoicePhase.IDLE;
            currentRoute = LiveCallService.AudioRoute.SPEAKER;
            muted = false;
        }

        if (wasActive) {
            main.post(() -> {
                listener.onAudioLevel(0.0f);
                listener.onPhaseChanged(LiveCallService.VoicePhase.IDLE);
                listener.onClosed();
            });
        }
    }
}
