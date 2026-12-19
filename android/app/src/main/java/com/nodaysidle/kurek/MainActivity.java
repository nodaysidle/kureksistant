package com.nodaysidle.kurek;

import android.Manifest;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.os.VibratorManager;
import android.speech.RecognitionListener;
import android.speech.RecognizerIntent;
import android.speech.SpeechRecognizer;
import android.speech.tts.TextToSpeech;
import android.view.LayoutInflater;
import android.view.View;
import android.view.inputmethod.EditorInfo;
import android.widget.Button;
import android.widget.Chronometer;
import android.widget.EditText;
import android.widget.ImageButton;
import android.widget.ImageView;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Toast;
import androidx.activity.EdgeToEdge;
import androidx.activity.SystemBarStyle;
import androidx.annotation.NonNull;
import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import androidx.core.graphics.Insets;
import androidx.core.view.ViewCompat;
import androidx.core.view.WindowInsetsCompat;
import androidx.recyclerview.widget.LinearLayoutManager;
import androidx.recyclerview.widget.LinearSmoothScroller;
import androidx.recyclerview.widget.RecyclerView;
import androidx.recyclerview.widget.SimpleItemAnimator;
import com.google.android.material.dialog.MaterialAlertDialogBuilder;
import com.google.android.material.materialswitch.MaterialSwitch;
import com.google.android.material.textfield.TextInputEditText;
import com.google.android.material.textfield.TextInputLayout;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicBoolean;

public class MainActivity extends AppCompatActivity {
    private static final int REQ_RECORD_AUDIO = 1001;
    private static final int REQ_LIVE_AUDIO = 1002;
    private static final int DEFAULT_PORT = 8790;
    private static final int LEVEL_PROGRESS_MAX = 1000;

    private RecyclerView recyclerChat;
    private ChatAdapter chatAdapter;
    private List<ChatMessage> messageList;
    private EditText editPrompt;
    private ImageButton btnSend, btnMic, btnSettings, btnSpeaker;
    private TextView txtStatus, txtHostLabel, chipLive;
    private View statusDot;

    // Live hands-free voice assistant panel views
    private View liveVoicePanel;
    private View livePhaseBadge;
    private View livePhaseDot;
    private TextView txtLivePhase;
    private Chronometer liveChronometer;
    private ProgressBar liveAudioLevel;
    private View btnLiveMute;
    private ImageView iconLiveMute;
    private TextView txtLiveMute;
    private View btnLiveRoute;
    private ImageView iconLiveRoute;
    private TextView txtLiveRoute;
    private View btnLiveEnd;
    private View btnLiveInterrupt;

    private Vibrator vibrator;
    private SpeechRecognizer speechRecognizer;
    private boolean isListeningSpeech = false;
    private String dictationBase = "";

    private TextToSpeech tts;
    private boolean isTtsInitialized = false;
    private boolean speakOutLoud = false;
    private AudioQueuePlayer audioPlayer;

    private final KurekClient client = new KurekClient();
    private static final int[] RECHECK_DELAYS_MS = {2000, 5000, 15000};
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final Handler recheckHandler = new Handler(Looper.getMainLooper());
    private int recheckGen = 0;

    private final SimpleDateFormat timeFormat = new SimpleDateFormat("HH:mm", Locale.getDefault());
    private final List<String> pendingLiveTools = new ArrayList<>();

    private String host = "";
    private int port = DEFAULT_PORT;
    private String token = "";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        // Material 3 dark surfaces: pin light icons on transparent status and navigation bars.
        EdgeToEdge.enable(this,
                SystemBarStyle.dark(Color.TRANSPARENT),
                SystemBarStyle.dark(Color.TRANSPARENT));
        if (Build.VERSION.SDK_INT >= 29) {
            getWindow().setNavigationBarContrastEnforced(false);
        }
        setContentView(R.layout.activity_main);
        applyWindowInsets();

        vibrator = resolveVibrator();
        audioPlayer = new AudioQueuePlayer(this);
        loadPreferences();

        initViews();
        setupChatRecycler();
        setupListeners();
        setupSpeechRecognizer();
        setupTts();

        refreshConnectionUi();
        CameraAlertService.startIfConfigured(this);
    }

    /** Top bar draws under the status bar; input bar sits above gesture nav or IME with zero overlap. */
    private void applyWindowInsets() {
        View root = findViewById(R.id.root);
        View header = findViewById(R.id.headerLayout);
        View input = findViewById(R.id.bottomInputLayout);
        final int headerTop = header.getPaddingTop();
        final int inputBottom = input.getPaddingBottom();
        ViewCompat.setOnApplyWindowInsetsListener(root, (v, insets) -> {
            Insets bars = insets.getInsets(
                    WindowInsetsCompat.Type.systemBars() | WindowInsetsCompat.Type.displayCutout());
            Insets ime = insets.getInsets(WindowInsetsCompat.Type.ime());
            v.setPadding(bars.left, 0, bars.right, 0);
            header.setPadding(header.getPaddingLeft(), headerTop + bars.top,
                    header.getPaddingRight(), header.getPaddingBottom());
            input.setPadding(input.getPaddingLeft(), input.getPaddingTop(),
                    input.getPaddingRight(), inputBottom + Math.max(bars.bottom, ime.bottom));
            return WindowInsetsCompat.CONSUMED;
        });
    }

    private boolean isUiAlive() {
        return !isFinishing() && !isDestroyed();
    }

    private void runOnUiIfAlive(Runnable action) {
        if (Looper.myLooper() == Looper.getMainLooper()) {
            if (isUiAlive()) action.run();
        } else {
            mainHandler.post(() -> {
                if (isUiAlive()) action.run();
            });
        }
    }

    private void loadPreferences() {
        host = KurekPrefs.getHost(this);
        port = KurekPrefs.getPort(this);
        token = KurekPrefs.getToken(this);
        speakOutLoud = KurekPrefs.isSpeakOutLoud(this);
        if (host == null) host = "";
        if (token == null) token = "";
    }

    private void savePreferences(String h, int p, String t, boolean speak) {
        KurekPrefs.save(this, h, p, t, speak);
        this.host = h;
        this.port = p;
        this.token = t;
        this.speakOutLoud = speak;
        updateSpeakerButtonUi();
        refreshConnectionUi();
        CameraAlertService.startIfConfigured(this);
    }

    private boolean isConfigured() {
        return KurekPrefs.isConfigured(this);
    }

    private void refreshConnectionUi() {
        if (!isConfigured()) {
            txtHostLabel.setText(R.string.host_unset);
            setStatusState("Setup", getColor(R.color.warn));
            return;
        }
        txtHostLabel.setText(host);
        if (LiveCallService.getState() == LiveCallService.State.IDLE) {
            pingServer();
        }
    }

    private void initViews() {
        recyclerChat = findViewById(R.id.recyclerChat);
        editPrompt = findViewById(R.id.editPrompt);
        btnSend = findViewById(R.id.btnSend);
        btnMic = findViewById(R.id.btnMic);
        btnSettings = findViewById(R.id.btnSettings);
        btnSpeaker = findViewById(R.id.btnSpeaker);
        txtStatus = findViewById(R.id.txtStatus);
        txtHostLabel = findViewById(R.id.txtHostLabel);
        statusDot = findViewById(R.id.statusDot);

        liveVoicePanel = findViewById(R.id.liveVoicePanel);
        livePhaseBadge = findViewById(R.id.livePhaseBadge);
        livePhaseDot = findViewById(R.id.livePhaseDot);
        txtLivePhase = findViewById(R.id.txtLivePhase);
        liveChronometer = findViewById(R.id.liveChronometer);
        liveAudioLevel = findViewById(R.id.liveAudioLevel);
        btnLiveMute = findViewById(R.id.btnLiveMute);
        iconLiveMute = findViewById(R.id.iconLiveMute);
        txtLiveMute = findViewById(R.id.txtLiveMute);
        btnLiveRoute = findViewById(R.id.btnLiveRoute);
        iconLiveRoute = findViewById(R.id.iconLiveRoute);
        txtLiveRoute = findViewById(R.id.txtLiveRoute);
        btnLiveEnd = findViewById(R.id.btnLiveEnd);
        btnLiveInterrupt = findViewById(R.id.btnLiveInterrupt);

        updateSpeakerButtonUi();

        chipLive = findViewById(R.id.chipLive);
        chipLive.setOnClickListener(v -> toggleLive());
        findViewById(R.id.btnTerminal).setOnClickListener(v -> dispatchUserPrompt("Open ghostty on my workstation."));
        findViewById(R.id.chipCamera).setOnClickListener(v -> dispatchUserPrompt("Check the entrance camera right now."));
        findViewById(R.id.chipSysStatus).setOnClickListener(v -> dispatchUserPrompt("Tell me my workstation's system activity: CPU load, memory, and temperatures."));
        findViewById(R.id.chipProjects).setOnClickListener(v -> dispatchUserPrompt("List all active projects in my nodaysidle vault"));
        findViewById(R.id.chipScreen).setOnClickListener(v -> dispatchUserPrompt("Inspect what is on the workstation screen right now"));
    }

    private void setupChatRecycler() {
        messageList = new ArrayList<>();
        chatAdapter = new ChatAdapter(messageList);
        LinearLayoutManager lm = new LinearLayoutManager(this);
        lm.setStackFromEnd(true);
        recyclerChat.setLayoutManager(lm);
        recyclerChat.setAdapter(chatAdapter);
        RecyclerView.ItemAnimator animator = recyclerChat.getItemAnimator();
        if (animator instanceof SimpleItemAnimator) {
            ((SimpleItemAnimator) animator).setSupportsChangeAnimations(false);
        }

        String welcomeText = isConfigured()
                ? "Kurek Remote ready. Speak or type instructions for your Arch workstation."
                : "Set your workstation host and remote token in Settings before sending prompts.";
        ChatMessage welcome = new ChatMessage(ChatMessage.TYPE_KUREK, welcomeText, getTime());
        messageList.add(welcome);
        chatAdapter.notifyItemInserted(0);
    }

    /** Scrolls so the bottom of the newest item, timestamp included, sits at the padded bottom edge. */
    private void scrollToLatest() {
        if (!isUiAlive() || recyclerChat == null || chatAdapter == null) return;
        int last = chatAdapter.getItemCount() - 1;
        RecyclerView.LayoutManager lm = recyclerChat.getLayoutManager();
        if (last < 0 || lm == null) return;
        LinearSmoothScroller scroller = new LinearSmoothScroller(this) {
            @Override
            protected int getVerticalSnapPreference() {
                return SNAP_TO_END;
            }
        };
        scroller.setTargetPosition(last);
        lm.startSmoothScroll(scroller);
    }

    private void setupListeners() {
        btnSend.setOnClickListener(v -> {
            String p = editPrompt.getText().toString().trim();
            if (!p.isEmpty()) {
                dispatchUserPrompt(p);
                editPrompt.setText("");
            }
        });

        editPrompt.setOnEditorActionListener((v, actionId, event) -> {
            if (actionId == EditorInfo.IME_ACTION_SEND) {
                btnSend.performClick();
                return true;
            }
            return false;
        });

        btnMic.setOnClickListener(v -> {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.RECORD_AUDIO}, REQ_RECORD_AUDIO);
                return;
            }
            toggleVoiceRecording();
        });

        btnSpeaker.setOnClickListener(v -> toggleSpeakOutLoud());
        btnSettings.setOnClickListener(v -> showSettingsDialog());

        btnLiveMute.setOnClickListener(v -> {
            if (LiveCallService.getState() == LiveCallService.State.IDLE) return;
            triggerHaptic(30);
            startService(LiveCallService.toggleMuteIntent(this));
        });

        btnLiveRoute.setOnClickListener(v -> {
            if (LiveCallService.getState() == LiveCallService.State.IDLE) return;
            triggerHaptic(30);
            startService(LiveCallService.cycleRouteIntent(this));
        });

        btnLiveInterrupt.setOnClickListener(v -> {
            if (LiveCallService.getState() == LiveCallService.State.IDLE) return;
            triggerHaptic(40);
            startService(LiveCallService.interruptIntent(this));
        });

        btnLiveEnd.setOnClickListener(v -> {
            if (LiveCallService.getState() == LiveCallService.State.IDLE) return;
            triggerHaptic(40);
            startService(LiveCallService.stopIntent(this));
        });
    }

    private void setupTts() {
        tts = new TextToSpeech(this, status -> {
            if (!isUiAlive() || tts == null) return;
            if (status == TextToSpeech.SUCCESS) {
                isTtsInitialized = true;
                try {
                    int res = tts.setLanguage(Locale.getDefault());
                    if (res == TextToSpeech.LANG_MISSING_DATA || res == TextToSpeech.LANG_NOT_SUPPORTED) {
                        tts.setLanguage(Locale.US);
                    }
                } catch (Exception ignored) {
                }
            }
        });
    }

    private void toggleSpeakOutLoud() {
        speakOutLoud = !speakOutLoud;
        KurekPrefs.setSpeakOutLoud(this, speakOutLoud);
        updateSpeakerButtonUi();
        triggerHaptic(40);
        if (!speakOutLoud) {
            stopAudio();
            Toast.makeText(this, R.string.voice_toast_off, Toast.LENGTH_SHORT).show();
        } else {
            Toast.makeText(this, R.string.voice_toast_on, Toast.LENGTH_SHORT).show();
        }
    }

    private void updateSpeakerButtonUi() {
        if (btnSpeaker != null) {
            btnSpeaker.setImageResource(speakOutLoud ? R.drawable.ic_volume_up : R.drawable.ic_volume_off);
            btnSpeaker.setBackgroundResource(speakOutLoud
                    ? R.drawable.bg_tonal_icon_button_active
                    : R.drawable.bg_tonal_icon_button);
        }
    }

    private void speakText(String text) {
        if (!speakOutLoud || !isTtsInitialized || tts == null || text == null || !isUiAlive()) return;
        String clean = text.replaceAll("[*#`_~]", "").trim();
        if (clean.isEmpty()) return;
        tts.speak(clean, TextToSpeech.QUEUE_ADD, null, "kurek_utt_" + System.currentTimeMillis());
    }

    private void stopAudio() {
        if (audioPlayer != null) {
            audioPlayer.stop();
        }
        if (tts != null) {
            tts.stop();
        }
    }

    private void setupSpeechRecognizer() {
        if (!SpeechRecognizer.isRecognitionAvailable(this)) return;

        speechRecognizer = SpeechRecognizer.createSpeechRecognizer(this);
        speechRecognizer.setRecognitionListener(new RecognitionListener() {
            @Override public void onReadyForSpeech(Bundle params) {}
            @Override public void onBeginningOfSpeech() {}
            @Override public void onRmsChanged(float rmsdB) {}
            @Override public void onBufferReceived(byte[] buffer) {}
            @Override
            public void onEndOfSpeech() {
                runOnUiIfAlive(() -> setListeningState(false));
            }
            @Override
            public void onError(int error) {
                runOnUiIfAlive(() -> {
                    setListeningState(false);
                    if (error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT) {
                        Toast.makeText(MainActivity.this, "Did not catch that", Toast.LENGTH_SHORT).show();
                    } else {
                        Toast.makeText(MainActivity.this, "Voice error: " + error, Toast.LENGTH_SHORT).show();
                    }
                });
            }
            @Override
            public void onResults(Bundle results) {
                runOnUiIfAlive(() -> {
                    setListeningState(false);
                    String text = firstMatch(results);
                    if (text != null) showDictation(text);
                });
            }
            @Override
            public void onPartialResults(Bundle partialResults) {
                runOnUiIfAlive(() -> {
                    String text = firstMatch(partialResults);
                    if (text != null) showDictation(text);
                });
            }
            @Override public void onEvent(int eventType, Bundle params) {}
        });
    }

    private static String firstMatch(Bundle results) {
        ArrayList<String> matches = results == null
                ? null : results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION);
        return matches == null || matches.isEmpty() ? null : matches.get(0);
    }

    /** Shows recognised text after what was typed before listening began, cursor at the end. */
    private void showDictation(String text) {
        String base = dictationBase.replaceAll("\\s+$", "");
        editPrompt.setText(base.isEmpty() ? text : base + " " + text);
        editPrompt.setSelection(editPrompt.getText().length());
    }

    private void toggleVoiceRecording() {
        stopAudio();
        if (speechRecognizer == null) return;
        if (isListeningSpeech) {
            speechRecognizer.stopListening();
            setListeningState(false);
        } else {
            Intent intent = new Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM);
            intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault());
            intent.putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, 6000L);
            intent.putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, 6000L);
            intent.putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_MINIMUM_LENGTH_MILLIS, 2000L);
            intent.putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true);
            dictationBase = editPrompt.getText().toString();
            speechRecognizer.startListening(intent);
            setListeningState(true);
            triggerHaptic(60);
        }
    }

    private void setListeningState(boolean listening) {
        isListeningSpeech = listening;
        btnMic.setBackgroundResource(listening ? R.drawable.bg_mic_button_active : R.drawable.bg_mic_button);
        btnMic.setImageTintList(ColorStateList.valueOf(
                getColor(listening ? R.color.on_error_container : R.color.on_surface)));
    }

    private void dispatchUserPrompt(String prompt) {
        if (!isConfigured()) {
            Toast.makeText(this, "Set host and token in Settings first", Toast.LENGTH_LONG).show();
            showSettingsDialog();
            return;
        }

        cancelRecheck();
        stopAudio();
        triggerHaptic(40);
        ChatMessage userMsg = new ChatMessage(ChatMessage.TYPE_USER, prompt, getTime());
        messageList.add(userMsg);
        int userPos = messageList.size() - 1;
        chatAdapter.notifyItemInserted(userPos);

        ChatMessage kurekMsg = new ChatMessage(ChatMessage.TYPE_KUREK, "Thinking...", getTime());
        kurekMsg.setPending(true);
        messageList.add(kurekMsg);
        int kurekPos = messageList.size() - 1;
        chatAdapter.notifyItemInserted(kurekPos);
        scrollToLatest();

        setStatusState("Thinking", getColor(R.color.warn));

        final StringBuilder streamedContent = new StringBuilder();
        final AtomicBoolean receivedAudioChunk = new AtomicBoolean(false);

        client.sendPrompt(host, port, token, prompt, speakOutLoud, new KurekClient.Callback() {
            @Override
            public void onToolCalled(String toolDescription) {
                runOnUiIfAlive(() -> {
                    triggerHaptic(20);
                    kurekMsg.addToolCall(toolDescription);
                    chatAdapter.notifyItemChanged(kurekPos);
                });
            }

            @Override
            public void onAudio(byte[] audioBytes) {
                receivedAudioChunk.set(true);
                if (speakOutLoud && isUiAlive()) {
                    if (tts != null) {
                        tts.stop();
                    }
                    if (audioPlayer != null) {
                        audioPlayer.enqueue(audioBytes);
                    }
                }
            }

            @Override
            public void onSentence(String sentence) {
                runOnUiIfAlive(() -> {
                    if (streamedContent.length() > 0) streamedContent.append(" ");
                    streamedContent.append(sentence);
                    kurekMsg.setText(streamedContent.toString());
                    kurekMsg.setPending(false);
                    chatAdapter.notifyItemChanged(kurekPos);
                    scrollToLatest();
                });
            }

            @Override
            public void onDone(String fullReply) {
                runOnUiIfAlive(() -> {
                    triggerHaptic(50);
                    String finalText = fullReply.isEmpty()
                            ? (streamedContent.length() > 0 ? streamedContent.toString() : "Action completed.")
                            : fullReply;
                    kurekMsg.setText(finalText);
                    kurekMsg.setPending(false);
                    chatAdapter.notifyItemChanged(kurekPos);
                    scrollToLatest();
                    if (LiveCallService.getState() == LiveCallService.State.IDLE) {
                        setStatusState("Online", getColor(R.color.primary));
                    }

                    if (speakOutLoud && !receivedAudioChunk.get()) {
                        speakText(finalText);
                    }
                });
            }

            @Override
            public void onError(String error) {
                runOnUiIfAlive(() -> {
                    if (streamedContent.length() > 0) {
                        kurekMsg.setPending(false);
                        chatAdapter.notifyItemChanged(kurekPos);
                        messageList.add(new ChatMessage(ChatMessage.TYPE_KUREK, "Error: " + error, getTime()));
                        chatAdapter.notifyItemInserted(messageList.size() - 1);
                        scrollToLatest();
                    } else {
                        kurekMsg.setText("Error: " + error);
                        kurekMsg.setPending(false);
                        chatAdapter.notifyItemChanged(kurekPos);
                    }
                    if (error != null && error.startsWith("Still finishing")) {
                        setStatusState("Busy", getColor(R.color.warn));
                    } else {
                        setStatusState("Error", getColor(R.color.error));
                    }
                    recheckAfterError();
                    if (speakOutLoud && !receivedAudioChunk.get()) {
                        speakText("Error: " + error);
                    }
                });
            }
        });
    }

    private void cancelRecheck() {
        recheckGen++;
        recheckHandler.removeCallbacksAndMessages(null);
    }

    private void recheckAfterError() {
        cancelRecheck();
        scheduleRecheck(recheckGen, 0);
    }

    private void scheduleRecheck(int gen, int step) {
        if (step >= RECHECK_DELAYS_MS.length) return;
        recheckHandler.postDelayed(() -> {
            if (!isUiAlive() || gen != recheckGen || !isConfigured()) return;
            client.checkStatus(host, port, token, new KurekClient.StatusCallback() {
                @Override
                public void onStatus(String state) {
                    runOnUiIfAlive(() -> {
                        if (gen != recheckGen) return;
                        if (LiveCallService.getState() == LiveCallService.State.IDLE) {
                            setStatusState("Online", getColor(R.color.primary));
                        }
                    });
                }

                @Override
                public void onError() {
                    runOnUiIfAlive(() -> {
                        if (gen != recheckGen) return;
                        setStatusState("Offline", getColor(R.color.offline));
                        scheduleRecheck(gen, step + 1);
                    });
                }
            });
        }, RECHECK_DELAYS_MS[step]);
    }

    private void pingServer() {
        if (!isConfigured()) {
            setStatusState("Setup", getColor(R.color.warn));
            return;
        }
        client.checkStatus(host, port, token, new KurekClient.StatusCallback() {
            @Override
            public void onStatus(String state) {
                runOnUiIfAlive(() -> {
                    if (LiveCallService.getState() == LiveCallService.State.IDLE) {
                        setStatusState("Online", getColor(R.color.primary));
                    }
                });
            }

            @Override
            public void onError() {
                runOnUiIfAlive(() -> {
                    if (LiveCallService.getState() == LiveCallService.State.IDLE) {
                        setStatusState("Offline", getColor(R.color.offline));
                    }
                });
            }
        });
    }

    private void setStatusState(String text, int dotColor) {
        if (!isUiAlive()) return;
        txtStatus.setText(text);
        statusDot.setBackgroundTintList(ColorStateList.valueOf(dotColor));
    }

    @SuppressWarnings("deprecation")
    private Vibrator resolveVibrator() {
        if (Build.VERSION.SDK_INT >= 31) {
            VibratorManager vm = (VibratorManager) getSystemService(Context.VIBRATOR_MANAGER_SERVICE);
            return vm != null ? vm.getDefaultVibrator() : null;
        }
        return (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
    }

    private void triggerHaptic(int ms) {
        if (vibrator != null && vibrator.hasVibrator()) {
            vibrator.vibrate(VibrationEffect.createOneShot(ms, VibrationEffect.DEFAULT_AMPLITUDE));
        }
    }

    private void showSettingsDialog() {
        if (!isUiAlive()) return;
        View dialogView = LayoutInflater.from(this).inflate(R.layout.dialog_settings, null);
        TextInputLayout tilHost = dialogView.findViewById(R.id.tilHost);
        TextInputLayout tilPort = dialogView.findViewById(R.id.tilPort);
        TextInputLayout tilToken = dialogView.findViewById(R.id.tilToken);
        TextInputEditText eHost = dialogView.findViewById(R.id.editHost);
        TextInputEditText ePort = dialogView.findViewById(R.id.editPort);
        TextInputEditText eToken = dialogView.findViewById(R.id.editToken);
        MaterialSwitch switchSpeak = dialogView.findViewById(R.id.switchSpeakOutLoud);

        eHost.setText(host);
        ePort.setText(String.valueOf(port));
        eToken.setText(token);
        if (switchSpeak != null) {
            switchSpeak.setChecked(speakOutLoud);
        }

        AlertDialog dialog = new MaterialAlertDialogBuilder(this)
                .setTitle(R.string.settings_title)
                .setView(dialogView)
                .setNegativeButton(R.string.settings_cancel, null)
                .setPositiveButton(R.string.settings_save, null)
                .create();

        dialog.show();

        Button positive = dialog.getButton(AlertDialog.BUTTON_POSITIVE);
        if (positive != null) {
            positive.setOnClickListener(v -> {
                tilHost.setError(null);
                tilPort.setError(null);
                tilToken.setError(null);

                String newHost = eHost.getText() == null ? "" : eHost.getText().toString().trim();
                String portStr = ePort.getText() == null ? "" : ePort.getText().toString().trim();
                String newToken = eToken.getText() == null ? "" : eToken.getText().toString().trim();
                boolean newSpeak = switchSpeak != null && switchSpeak.isChecked();

                boolean valid = true;
                if (newHost.isEmpty()) {
                    tilHost.setError("Host is required");
                    valid = false;
                }
                int newPort = DEFAULT_PORT;
                if (!portStr.isEmpty()) {
                    try {
                        newPort = Integer.parseInt(portStr);
                        if (newPort < 1 || newPort > 65535) {
                            tilPort.setError("Port must be 1-65535");
                            valid = false;
                        }
                    } catch (NumberFormatException ex) {
                        tilPort.setError("Invalid port");
                        valid = false;
                    }
                }
                if (newToken.isEmpty()) {
                    tilToken.setError("Token is required");
                    valid = false;
                }
                if (!valid) return;

                savePreferences(newHost, newPort, newToken, newSpeak);
                dialog.dismiss();
                Toast.makeText(this, "Settings saved", Toast.LENGTH_SHORT).show();
            });
        }
    }

    private String getTime() {
        synchronized (timeFormat) {
            return timeFormat.format(new Date());
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, @NonNull String[] permissions, @NonNull int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        boolean granted = grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED;
        if (requestCode == REQ_RECORD_AUDIO && granted) {
            toggleVoiceRecording();
        } else if (requestCode == REQ_LIVE_AUDIO
                && ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            toggleLive();
        }
    }

    private void toggleLive() {
        if (LiveCallService.getState() != LiveCallService.State.IDLE) {
            startService(LiveCallService.stopIntent(this));
            return;
        }
        if (!isConfigured()) {
            Toast.makeText(this, "Set host and token in Settings first", Toast.LENGTH_LONG).show();
            showSettingsDialog();
            return;
        }
        boolean needMic = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED;
        boolean needNotif = Build.VERSION.SDK_INT >= 33
                && !KurekPrefs.hasAskedNotifications(this)
                && ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED;
        if (needNotif) {
            KurekPrefs.markAskedNotifications(this);
        }
        if (needMic || needNotif) {
            List<String> ask = new ArrayList<>();
            if (needMic) ask.add(Manifest.permission.RECORD_AUDIO);
            if (needNotif) ask.add(Manifest.permission.POST_NOTIFICATIONS);
            ActivityCompat.requestPermissions(this, ask.toArray(new String[0]), REQ_LIVE_AUDIO);
            return;
        }
        client.cancelActivePrompt();
        stopAudio();
        triggerHaptic(40);
        ContextCompat.startForegroundService(this, LiveCallService.startIntent(this));
    }

    private void applyLiveState(LiveCallService.State state) {
        if (!isUiAlive()) return;
        switch (state) {
            case CONNECTING:
                chipLive.setText(R.string.live_connecting);
                chipLive.setBackgroundResource(R.drawable.bg_chip_connecting);
                chipLive.setTextColor(getColor(R.color.warn));
                setStatusState(getString(R.string.live_connecting), getColor(R.color.warn));
                liveVoicePanel.setVisibility(View.VISIBLE);
                liveChronometer.stop();
                liveChronometer.setVisibility(View.GONE);
                liveAudioLevel.setProgress(0);
                setPhaseBadge(R.string.live_connecting, R.color.warn, R.color.warn_container, R.color.warn);
                btnLiveInterrupt.setVisibility(View.GONE);
                break;

            case LIVE:
                chipLive.setText(R.string.live_end_chip);
                chipLive.setBackgroundResource(R.drawable.bg_chip_active);
                chipLive.setTextColor(getColor(R.color.on_primary_container));
                setStatusState(getString(R.string.status_voice_active), getColor(R.color.primary));
                liveVoicePanel.setVisibility(View.VISIBLE);
                long base = LiveCallService.getLiveBase();
                liveChronometer.setBase(base > 0L ? base : SystemClock.elapsedRealtime());
                liveChronometer.setVisibility(View.VISIBLE);
                liveChronometer.start();
                applyVoicePhase(LiveCallService.getPhase());
                scrollToLatest();
                break;

            default:
                chipLive.setText(R.string.preset_live);
                chipLive.setBackgroundResource(R.drawable.bg_chip);
                chipLive.setTextColor(getColor(R.color.on_surface));
                liveChronometer.stop();
                liveChronometer.setVisibility(View.GONE);
                liveAudioLevel.setProgress(0);
                liveVoicePanel.setVisibility(View.GONE);
                btnLiveInterrupt.setVisibility(View.GONE);
                pendingLiveTools.clear();
                break;
        }
    }

    private void applyVoicePhase(LiveCallService.VoicePhase phase) {
        if (!isUiAlive()) return;
        if (LiveCallService.getState() != LiveCallService.State.LIVE) return;

        if (phase == null) phase = LiveCallService.VoicePhase.IDLE;
        switch (phase) {
            case LISTENING:
                setPhaseBadge(R.string.live_listening, R.color.primary, R.color.primary_container, R.color.on_primary_container);
                btnLiveInterrupt.setVisibility(View.GONE);
                break;
            case THINKING:
                setPhaseBadge(R.string.live_thinking, R.color.warn, R.color.warn_container, R.color.warn);
                btnLiveInterrupt.setVisibility(View.VISIBLE);
                break;
            case SPEAKING:
                setPhaseBadge(R.string.live_speaking, R.color.primary, R.color.primary_container, R.color.on_primary_container);
                btnLiveInterrupt.setVisibility(View.VISIBLE);
                break;
            default:
                setPhaseBadge(R.string.status_voice_active, R.color.primary, R.color.surface_container_highest, R.color.on_surface);
                btnLiveInterrupt.setVisibility(View.GONE);
                break;
        }
    }

    private void setPhaseBadge(int labelRes, int dotColorRes, int badgeBgRes, int textColorRes) {
        txtLivePhase.setText(labelRes);
        txtLivePhase.setTextColor(getColor(textColorRes));
        livePhaseDot.setBackgroundTintList(ColorStateList.valueOf(getColor(dotColorRes)));
        livePhaseBadge.setBackgroundTintList(ColorStateList.valueOf(getColor(badgeBgRes)));
    }

    private void updateAudioLevel(float level) {
        if (!isUiAlive() || liveAudioLevel == null) return;
        if (Float.isNaN(level) || Float.isInfinite(level)) level = 0f;
        float clamped = Math.max(0f, Math.min(1f, level));
        int target = Math.round(clamped * LEVEL_PROGRESS_MAX);
        liveAudioLevel.setProgress(target);
    }

    private void applyMutedState(boolean muted) {
        if (!isUiAlive()) return;
        btnLiveMute.setBackgroundResource(muted ? R.drawable.bg_live_control_warn : R.drawable.bg_live_control);
        iconLiveMute.setImageResource(muted ? R.drawable.ic_mic_off : R.drawable.ic_mic);
        int fg = getColor(muted ? R.color.warn : R.color.on_surface);
        iconLiveMute.setImageTintList(ColorStateList.valueOf(fg));
        txtLiveMute.setText(muted ? R.string.live_muted : R.string.live_mute);
        txtLiveMute.setTextColor(fg);
    }

    private void applyRouteState(LiveCallService.AudioRoute route) {
        if (!isUiAlive()) return;
        if (route == null) route = LiveCallService.AudioRoute.SPEAKER;
        switch (route) {
            case BLUETOOTH:
                iconLiveRoute.setImageResource(R.drawable.ic_bluetooth_audio);
                txtLiveRoute.setText(R.string.live_route_bluetooth);
                break;
            case EARPIECE:
                iconLiveRoute.setImageResource(R.drawable.ic_earpiece);
                txtLiveRoute.setText(R.string.live_route_earpiece);
                break;
            default:
                iconLiveRoute.setImageResource(R.drawable.ic_speaker);
                txtLiveRoute.setText(R.string.live_route_speaker);
                break;
        }
    }

    private final LiveCallService.Listener liveListener = new LiveCallService.Listener() {
        @Override
        public void onStateChanged(LiveCallService.State state) {
            runOnUiIfAlive(() -> {
                applyLiveState(state);
                if (state == LiveCallService.State.IDLE) pingServer();
            });
        }

        @Override
        public void onPhaseChanged(LiveCallService.VoicePhase phase) {
            runOnUiIfAlive(() -> applyVoicePhase(phase));
        }

        @Override
        public void onAudioLevel(float level) {
            runOnUiIfAlive(() -> updateAudioLevel(level));
        }

        @Override
        public void onMutedChanged(boolean muted) {
            runOnUiIfAlive(() -> applyMutedState(muted));
        }

        @Override
        public void onRouteChanged(LiveCallService.AudioRoute route) {
            runOnUiIfAlive(() -> applyRouteState(route));
        }

        @Override
        public void onUserText(String text) {
            runOnUiIfAlive(() -> appendLiveMessage(ChatMessage.TYPE_USER, text));
        }

        @Override
        public void onKurekText(String text) {
            runOnUiIfAlive(() -> appendLiveMessage(ChatMessage.TYPE_KUREK, text));
        }

        @Override
        public void onTool(String description) {
            runOnUiIfAlive(() -> pendingLiveTools.add(description));
        }

        @Override
        public void onError(String message) {
            runOnUiIfAlive(() -> {
                if (message != null && !message.isEmpty()) {
                    Toast.makeText(MainActivity.this, message, Toast.LENGTH_LONG).show();
                }
            });
        }
    };

    @Override
    protected void onStart() {
        super.onStart();
        LiveCallService.addListener(liveListener);
        applyLiveState(LiveCallService.getState());
        applyVoicePhase(LiveCallService.getPhase());
        applyMutedState(LiveCallService.isMuted());
        applyRouteState(LiveCallService.getAudioRoute());
    }

    @Override
    protected void onPause() {
        cancelRecheck();
        super.onPause();
    }

    @Override
    protected void onStop() {
        LiveCallService.removeListener(liveListener);
        if (liveChronometer != null) {
            liveChronometer.stop();
        }
        super.onStop();
    }

    private void appendLiveMessage(int type, String text) {
        if (!isUiAlive() || text == null || text.trim().isEmpty()) return;
        ChatMessage msg = new ChatMessage(type, text, getTime());
        if (type == ChatMessage.TYPE_KUREK) {
            for (String t : pendingLiveTools) msg.addToolCall(t);
            pendingLiveTools.clear();
        }
        messageList.add(msg);
        int pos = messageList.size() - 1;
        chatAdapter.notifyItemInserted(pos);
        scrollToLatest();
    }

    @Override
    protected void onDestroy() {
        cancelRecheck();
        mainHandler.removeCallbacksAndMessages(null);
        client.cancelActivePrompt();
        if (audioPlayer != null) {
            audioPlayer.release();
            audioPlayer = null;
        }
        if (speechRecognizer != null) {
            speechRecognizer.destroy();
            speechRecognizer = null;
        }
        if (tts != null) {
            tts.stop();
            tts.shutdown();
            tts = null;
        }
        super.onDestroy();
    }
}
