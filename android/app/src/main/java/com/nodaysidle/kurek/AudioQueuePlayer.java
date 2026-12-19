package com.nodaysidle.kurek;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.MediaDataSource;
import android.media.MediaPlayer;
import android.os.Process;
import android.util.Log;

import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Off-main-thread sequential audio chunk player backed by in-memory MediaDataSource.
 * Eliminates temp files, File.deleteOnExit() leaks, and main-thread MediaPlayer.prepare() ANRs.
 */
public class AudioQueuePlayer {
    private static final String TAG = "AudioQueuePlayer";

    private final ExecutorService executor;
    private final AtomicLong generation = new AtomicLong(0);
    private final Object stateLock = new Object();
    private volatile boolean released = false;
    private CountDownLatch activeLatch = null;

    public AudioQueuePlayer(Context context) {
        // Keep Context parameter for binary/source compatibility; no disk cache needed.
        this.executor = Executors.newSingleThreadExecutor(r -> {
            Thread t = new Thread(() -> {
                Process.setThreadPriority(Process.THREAD_PRIORITY_AUDIO);
                r.run();
            }, "kurek-audio-queue");
            t.setDaemon(true);
            return t;
        });
    }

    public void enqueue(byte[] audioBytes) {
        if (released || audioBytes == null || audioBytes.length == 0) {
            return;
        }
        final long gen = generation.get();
        final byte[] payload = audioBytes;
        try {
            executor.execute(() -> playBlocking(payload, gen));
        } catch (RejectedExecutionException ignored) {
            // Player was released concurrently.
        }
    }

    public void stop() {
        generation.incrementAndGet();
        synchronized (stateLock) {
            if (activeLatch != null) {
                activeLatch.countDown();
            }
        }
    }

    public void release() {
        released = true;
        stop();
        executor.shutdownNow();
    }

    private void playBlocking(byte[] bytes, long gen) {
        if (released || gen != generation.get()) {
            return;
        }
        MediaPlayer mp = null;
        CountDownLatch done = new CountDownLatch(1);
        try {
            synchronized (stateLock) {
                if (released || gen != generation.get()) {
                    return;
                }
                activeLatch = done;
            }

            mp = new MediaPlayer();
            mp.setAudioAttributes(buildAssistantAttributes());
            mp.setDataSource(new ByteArrayMediaDataSource(bytes));
            mp.setOnCompletionListener(player -> done.countDown());
            mp.setOnErrorListener((player, what, extra) -> {
                Log.w(TAG, "MediaPlayer error what=" + what + " extra=" + extra);
                done.countDown();
                return true;
            });

            // Runs exclusively on the dedicated background audio thread, never the main thread.
            mp.prepare();

            if (released || gen != generation.get()) {
                return;
            }
            mp.start();
            done.await();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (Exception e) {
            Log.w(TAG, "Failed to play audio chunk", e);
        } finally {
            synchronized (stateLock) {
                if (activeLatch == done) {
                    activeLatch = null;
                }
            }
            if (mp != null) {
                try {
                    if (mp.isPlaying()) {
                        mp.stop();
                    }
                } catch (Exception ignored) {
                }
                try {
                    mp.reset();
                } catch (Exception ignored) {
                }
                try {
                    mp.release();
                } catch (Exception ignored) {
                }
            }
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

    private static final class ByteArrayMediaDataSource extends MediaDataSource {
        private final byte[] data;

        ByteArrayMediaDataSource(byte[] data) {
            this.data = data;
        }

        @Override
        public int readAt(long position, byte[] buffer, int offset, int size) {
            if (position < 0 || position >= data.length) {
                return -1;
            }
            int remaining = (int) (data.length - position);
            int toCopy = Math.min(size, remaining);
            System.arraycopy(data, (int) position, buffer, offset, toCopy);
            return toCopy;
        }

        @Override
        public long getSize() {
            return data.length;
        }

        @Override
        public void close() {
            // No external resources to close.
        }
    }
}
