package com.nodaysidle.kurek;

import android.os.Handler;
import android.os.Looper;
import android.util.Base64;

import androidx.annotation.NonNull;

import org.json.JSONObject;

import java.io.IOException;
import java.util.concurrent.atomic.AtomicReference;

import okhttp3.Call;
import okhttp3.MediaType;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;
import okio.BufferedSource;

/**
 * HTTP/SSE client for the Kurek daemon backed by shared KurekHttp OkHttpClient instances.
 */
public class KurekClient {
    private static final MediaType JSON_MEDIA_TYPE = MediaType.get("application/json; charset=utf-8");

    public interface Callback {
        void onToolCalled(String toolDescription);
        void onSentence(String sentence);
        void onAudio(byte[] audioBytes);
        void onDone(String fullReply);
        void onError(String error);
    }

    public interface StatusCallback {
        void onStatus(String state);
        void onError();
    }

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final AtomicReference<Call> activePromptCall = new AtomicReference<>();

    public void cancelActivePrompt() {
        Call call = activePromptCall.getAndSet(null);
        if (call != null) {
            call.cancel();
        }
    }

    public void checkStatus(String host, int port, String token, StatusCallback cb) {
        if (host == null || host.trim().isEmpty()) {
            mainHandler.post(cb::onError);
            return;
        }
        Request request;
        try {
            Request.Builder rb = new Request.Builder()
                    .url("http://" + host.trim() + ":" + port + "/status")
                    .get();
            if (token != null && !token.trim().isEmpty()) {
                rb.header("Authorization", "Bearer " + token.trim());
            }
            request = rb.build();
        } catch (IllegalArgumentException e) {
            mainHandler.post(cb::onError);
            return;
        }

        KurekHttp.statusClient().newCall(request).enqueue(new okhttp3.Callback() {
            @Override
            public void onFailure(@NonNull Call call, @NonNull IOException e) {
                mainHandler.post(cb::onError);
            }

            @Override
            public void onResponse(@NonNull Call call, @NonNull Response response) {
                try (Response res = response) {
                    ResponseBody body = res.body();
                    if (!res.isSuccessful() || body == null) {
                        mainHandler.post(cb::onError);
                        return;
                    }
                    String text = body.string();
                    JSONObject json = new JSONObject(text);
                    String state = json.optString("state", "ONLINE");
                    mainHandler.post(() -> cb.onStatus(state));
                } catch (Exception e) {
                    mainHandler.post(cb::onError);
                }
            }
        });
    }

    public void sendPrompt(String host, int port, String token, String prompt, Callback cb) {
        sendPrompt(host, port, token, prompt, false, cb);
    }

    public void sendPrompt(String host, int port, String token, String prompt, boolean streamAudio, Callback cb) {
        if (host == null || host.trim().isEmpty()) {
            mainHandler.post(() -> cb.onError("Server host is not configured."));
            return;
        }
        Request request;
        try {
            JSONObject payload = new JSONObject();
            payload.put("prompt", prompt);
            payload.put("remote", true);
            payload.put("stream_audio", streamAudio);

            Request.Builder rb = new Request.Builder()
                    .url("http://" + host.trim() + ":" + port + "/remote/prompt")
                    .header("Accept", "text/event-stream")
                    .post(RequestBody.create(payload.toString(), JSON_MEDIA_TYPE));
            if (token != null && !token.trim().isEmpty()) {
                rb.header("Authorization", "Bearer " + token.trim());
            }
            request = rb.build();
        } catch (Exception e) {
            mainHandler.post(() -> cb.onError("Invalid request: " + e.getMessage()));
            return;
        }

        Call call = KurekHttp.sseClient().newCall(request);
        Call prev = activePromptCall.getAndSet(call);
        if (prev != null) {
            prev.cancel();
        }

        call.enqueue(new okhttp3.Callback() {
            @Override
            public void onFailure(@NonNull Call c, @NonNull IOException e) {
                activePromptCall.compareAndSet(c, null);
                if (c.isCanceled()) {
                    return;
                }
                mainHandler.post(() -> cb.onError("Connection failed: " + e.getMessage()));
            }

            @Override
            public void onResponse(@NonNull Call c, @NonNull Response response) {
                boolean finished = false;
                try (Response res = response) {
                    ResponseBody body = res.body();
                    if (!res.isSuccessful()) {
                        String err = "HTTP " + res.code();
                        if (body != null) {
                            String raw = body.string();
                            if (!raw.isEmpty()) {
                                int nl = raw.indexOf('\n');
                                err = (nl >= 0 ? raw.substring(0, nl) : raw).trim();
                            }
                        }
                        if (!c.isCanceled()) {
                            final String finalErr = err;
                            finished = true;
                            mainHandler.post(() -> cb.onError("Server error: " + finalErr));
                        }
                        return;
                    }
                    if (body == null) {
                        if (!c.isCanceled()) {
                            finished = true;
                            mainHandler.post(() -> cb.onError("Empty response from server."));
                        }
                        return;
                    }

                    BufferedSource source = body.source();
                    String line;
                    while (!c.isCanceled() && (line = source.readUtf8Line()) != null) {
                        line = line.trim();
                        if (line.isEmpty() || !line.startsWith("data:")) {
                            continue;
                        }
                        String jsonStr = line.substring(5).trim();
                        if (jsonStr.isEmpty()) {
                            continue;
                        }

                        JSONObject event;
                        try {
                            event = new JSONObject(jsonStr);
                        } catch (Exception ignored) {
                            continue;
                        }
                        String type = event.optString("type");

                        if ("audio".equals(type) || event.has("audio")) {
                            String audioB64 = event.optString("audio", "");
                            if (!audioB64.isEmpty()) {
                                try {
                                    byte[] audioBytes = Base64.decode(audioB64, Base64.DEFAULT);
                                    if (audioBytes.length > 0 && !c.isCanceled()) {
                                        mainHandler.post(() -> cb.onAudio(audioBytes));
                                    }
                                } catch (Exception ignored) {
                                }
                            }
                            if ("audio".equals(type)) {
                                continue;
                            }
                        }

                        if ("tool".equals(type)) {
                            String desc = event.optString("description", "executing action");
                            if (!c.isCanceled()) {
                                mainHandler.post(() -> cb.onToolCalled(desc));
                            }
                        } else if ("sentence".equals(type)) {
                            String sentence = event.optString("sentence", "");
                            if (!c.isCanceled()) {
                                mainHandler.post(() -> cb.onSentence(sentence));
                            }
                        } else if ("done".equals(type)) {
                            String fullReply = event.optString("reply", "");
                            finished = true;
                            if (!c.isCanceled()) {
                                mainHandler.post(() -> cb.onDone(fullReply));
                            }
                            break;
                        } else if ("error".equals(type)) {
                            String error = event.optString("error", "Unknown error");
                            finished = true;
                            if (!c.isCanceled()) {
                                mainHandler.post(() -> cb.onError(error));
                            }
                            break;
                        }
                    }

                    if (!finished && !c.isCanceled()) {
                        finished = true;
                        mainHandler.post(() -> cb.onError("Connection closed before the reply finished."));
                    }
                } catch (Exception e) {
                    if (!finished && !c.isCanceled()) {
                        mainHandler.post(() -> cb.onError("Connection failed: " + e.getMessage()));
                    }
                } finally {
                    activePromptCall.compareAndSet(c, null);
                }
            }
        });
    }
}
