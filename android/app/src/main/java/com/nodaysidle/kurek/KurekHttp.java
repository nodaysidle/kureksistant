package com.nodaysidle.kurek;

import java.util.concurrent.TimeUnit;

import okhttp3.OkHttpClient;

/**
 * Shared OkHttpClient registry so HTTP, SSE, WebSocket, and alert polling reuse
 * a single connection pool and dispatcher thread pool without per-session leaks.
 */
public final class KurekHttp {
    private static final OkHttpClient BASE = new OkHttpClient.Builder()
            .connectTimeout(5, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .retryOnConnectionFailure(true)
            .build();

    private static final OkHttpClient STATUS = BASE.newBuilder()
            .connectTimeout(2500, TimeUnit.MILLISECONDS)
            .readTimeout(2500, TimeUnit.MILLISECONDS)
            .writeTimeout(2500, TimeUnit.MILLISECONDS)
            .build();

    private static final OkHttpClient SSE = BASE.newBuilder()
            .connectTimeout(6, TimeUnit.SECONDS)
            .readTimeout(120, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .build();

    private static final OkHttpClient WEBSOCKET = BASE.newBuilder()
            .connectTimeout(6, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build();

    private static final OkHttpClient ALERTS = BASE.newBuilder()
            .connectTimeout(3, TimeUnit.SECONDS)
            .readTimeout(5, TimeUnit.SECONDS)
            .writeTimeout(5, TimeUnit.SECONDS)
            .build();

    private KurekHttp() {}

    public static OkHttpClient client() {
        return BASE;
    }

    public static OkHttpClient statusClient() {
        return STATUS;
    }

    public static OkHttpClient sseClient() {
        return SSE;
    }

    public static OkHttpClient webSocketClient() {
        return WEBSOCKET;
    }

    public static OkHttpClient alertClient() {
        return ALERTS;
    }
}
