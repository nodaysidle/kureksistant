"""
Text-to-Speech for Kurek.

CloudTTSEngine    – x.ai's Grok voice, served through OpenRouter, then Gemini TTS,
                    played through the persistent mpv PipeWire sink.
SystemSpeechEngine – local fallback via `spd-say` (speech-dispatcher), or `say`
                    on macOS.

TTSPlayer wraps an engine. Besides blocking speak(), it runs a streaming
sentence queue: the daemon enqueues sentences as DeepSeek produces them and a
single worker thread synthesizes them in order, appending each clip to mpv.
The LLM stream therefore never waits on a TTS round trip, and clip N+1 is
synthesized while clip N plays.
"""
from __future__ import annotations

import array
import base64
import io
import os
import queue as _queue
import shutil
import subprocess
import sys
import tempfile
import threading
import wave
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable, Iterator, Optional

import requests

import sounddevice as sd

from core.timing import current_timing, mark as timing_mark, set_current as timing_set_current


# ---------------------------------------------------------------------------
# Audio playback helpers
# ---------------------------------------------------------------------------

def _play_audio_bytes(audio_bytes: bytes, append: bool = False) -> None:
    """Play MP3/WAV/OGG bytes via the PipeWire mpv sink, else a one-shot player."""
    try:
        from core.mpv_sink import get_mpv_sink
        if get_mpv_sink().play_bytes(audio_bytes, append=append):
            return
    except Exception as e:
        print(f"[AudioPlay] PipeWire mpv sink notice: {e}")

    player = next(
        (p for p in ("mpv", "pw-play", "paplay", "aplay") if shutil.which(p)),
        None,
    )
    if player is None:
        print("[AudioPlay] No audio player found (install mpv).")
        return

    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(audio_bytes)
            temp_path = f.name
        cmd = [player]
        if player == "mpv":
            cmd.extend(["--no-video", "--really-quiet"])
        cmd.append(temp_path)
        subprocess.run(cmd, check=False, timeout=120)
    except Exception as e:
        print(f"[AudioPlay] {player} playback notice: {e}")
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# PCM 24 kHz decoding & ordered concurrent TTS prefetch
# ---------------------------------------------------------------------------

def _decode_wav_to_pcm_fallback(audio_bytes: bytes, target_rate: int = 24000) -> bytes:
    """Pure-Python WAV -> PCM16 LE mono decoder with linear resampling."""
    if not audio_bytes:
        return b""
    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            src_rate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError, OSError, ValueError):
        return b""

    if not raw or nchannels <= 0 or src_rate <= 0:
        return b""

    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
        if sys.byteorder != "little":
            samples.byteswap()
        interleaved: list[float] = [float(s) for s in samples]
    elif sampwidth == 1:
        interleaved = [(b - 128) * 256.0 for b in raw]
    elif sampwidth == 4:
        usable = len(raw) - (len(raw) % 4)
        ints = array.array("i")
        ints.frombytes(raw[:usable])
        if sys.byteorder != "little":
            ints.byteswap()
        interleaved = [float(s >> 16) for s in ints]
    else:
        return b""

    if not interleaved:
        return b""

    if nchannels == 1:
        mono = interleaved
    else:
        frame_count = len(interleaved) // nchannels
        inv_ch = 1.0 / nchannels
        mono = [
            sum(interleaved[i * nchannels : (i + 1) * nchannels]) * inv_ch
            for i in range(frame_count)
        ]

    if not mono:
        return b""

    if src_rate != target_rate:
        src_len = len(mono)
        dst_len = max(1, int(round(src_len * target_rate / src_rate)))
        if src_len == 1:
            resampled = [mono[0]] * dst_len
        else:
            step = src_rate / target_rate
            last_idx = src_len - 1
            resampled = []
            for i in range(dst_len):
                pos = i * step
                if pos >= last_idx:
                    resampled.append(mono[last_idx])
                else:
                    lo = int(pos)
                    frac = pos - lo
                    resampled.append(mono[lo] + (mono[lo + 1] - mono[lo]) * frac)
        mono = resampled

    out = array.array(
        "h",
        (max(-32768, min(32767, int(round(s)))) for s in mono),
    )
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def decode_audio_to_pcm24k(audio_bytes: bytes, target_rate: int = 24000) -> bytes:
    """Decode MP3/WAV/OGG bytes to PCM16 LE mono at ``target_rate`` Hz (default 24 kHz).

    Uses an ``ffmpeg`` subprocess pipe when available, falling back to a pure-Python
    ``wave`` + linear-resample decoder for WAV input.
    """
    if not audio_bytes:
        return b""

    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-f",
                    "s16le",
                    "-acodec",
                    "pcm_s16le",
                    "-ac",
                    "1",
                    "-ar",
                    str(target_rate),
                    "pipe:1",
                ],
                input=audio_bytes,
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                usable = len(proc.stdout) - (len(proc.stdout) % 2)
                return proc.stdout[:usable]
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[TTS Decode] ffmpeg failed, trying WAV fallback: {exc}", flush=True)

    return _decode_wav_to_pcm_fallback(audio_bytes, target_rate=target_rate)


class OrderedTTSPrefetcher:
    """Synthesize sentences concurrently (2-3 workers) and yield results in strict order.

    Sentence N+1 synthesizes while sentence N streams to the client. Supports
    per-turn cancellation and optional PCM decoding inside the worker threads.
    """

    def __init__(
        self,
        synthesize_fn: Callable[[str], bytes | None],
        *,
        max_workers: int = 3,
        cancel_event: threading.Event | None = None,
        decode_pcm_rate: int | None = None,
    ) -> None:
        self._synthesize_fn = synthesize_fn
        self._cancel = cancel_event or threading.Event()
        self._decode_pcm_rate = decode_pcm_rate
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, min(max_workers, 4)),
            thread_name_prefix="kurek-tts-prefetch",
        )
        self._pending: _queue.Queue[tuple[str, Future[bytes | None]] | None] = _queue.Queue()
        self._closed = False
        self._lock = threading.Lock()

    def _run_one(self, text: str) -> bytes | None:
        if self._cancel.is_set():
            return None
        audio = self._synthesize_fn(text)
        if not audio or self._cancel.is_set():
            return None
        if self._decode_pcm_rate is not None:
            pcm = decode_audio_to_pcm24k(audio, target_rate=self._decode_pcm_rate)
            return pcm or None
        return audio

    def submit(self, text: str) -> None:
        """Schedule synthesis for ``text`` without blocking the caller."""
        if not text or not text.strip():
            return
        with self._lock:
            if self._closed or self._cancel.is_set():
                return
            fut: Future[bytes | None] = self._pool.submit(self._run_one, text)
            self._pending.put((text, fut))

    def close(self) -> None:
        """Signal that no more sentences will be submitted."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._pending.put(None)

    def cancel(self) -> None:
        """Abort pending synthesis and wake any consumer immediately."""
        self._cancel.set()
        self.close()
        while True:
            try:
                item = self._pending.get_nowait()
            except _queue.Empty:
                break
            if item is not None:
                item[1].cancel()
        self._pending.put(None)

    def iter_results(self) -> Iterator[tuple[str, bytes | None]]:
        """Yield ``(text, audio_or_pcm_bytes)`` in strict submission order."""
        try:
            while not self._cancel.is_set():
                try:
                    item = self._pending.get(timeout=0.05)
                except _queue.Empty:
                    continue
                if item is None:
                    break
                text, fut = item
                while not self._cancel.is_set():
                    try:
                        data = fut.result(timeout=0.05)
                        break
                    except TimeoutError:
                        continue
                    except (RuntimeError, ValueError, OSError) as exc:
                        print(f"[TTS Prefetch] worker error: {exc}", flush=True)
                        data = None
                        break
                else:
                    fut.cancel()
                    break
                if self._cancel.is_set():
                    break
                yield text, data
        finally:
            self._pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------
# Engines
# ---------------------------------------------------------------------------

class SystemSpeechEngine:
    """Local speech fallback: `spd-say` on Linux, `say` on macOS."""

    def __init__(self, voice: str = ""):
        self.voice = voice

    @staticmethod
    def available() -> bool:
        return bool(shutil.which("spd-say") or (sys.platform == "darwin" and shutil.which("say")))

    @staticmethod
    def _spd_has_synthesizer() -> bool:
        """With no synthesizer installed, spd-say plays a stock clip, not the text."""
        try:
            out = subprocess.run(
                ["spd-say", "-O"], capture_output=True, text=True, timeout=5
            ).stdout
        except Exception:
            return False
        return any(line.strip() for line in out.splitlines()[1:])

    def speak(self, text: str, append: bool = False) -> None:
        if sys.platform == "darwin" and shutil.which("say"):
            cmd = ["say"] + (["-v", self.voice] if self.voice else []) + [text]
        elif shutil.which("spd-say"):
            if not self._spd_has_synthesizer():
                print(f"[Speech Synth] spd-say has no synthesizer; silent: {text}")
                return
            # -w: wait until spoken, so the daemon's SPEAKING state is truthful.
            cmd = ["spd-say", "-w", text]
        else:
            print(f"[Speech Synth] No spd-say available; cannot speak: {text}")
            return
        try:
            subprocess.run(cmd, check=False, timeout=120)
        except Exception as e:
            print(f"[Speech Synth] Error: {e}")


# Backwards-compatible name used by older callers.


# Grok voice names that were renamed: the old name is accepted and mapped to the current one.
_VOICE_ALIASES = {
    "sol": "sal",
}

# The free tier allows 3 requests a minute per model, so a 429 moves to the next.
_GEMINI_TTS_MODELS = (
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
)


class CloudTTSEngine:
    """Cloud text-to-speech: x.ai's Grok voice served through OpenRouter, then Gemini.

    Kurek holds no x.ai account and sends nothing to x.ai directly."""

    def __init__(self, voice_id: str = "altair"):
        from memory.config_manager import (
            get_gemini_key,
            get_openrouter_api_key,
        )
        self.openrouter_key = get_openrouter_api_key() or ""
        self.gemini_key = get_gemini_key() or ""
        # KUREK_TTS_VOICE overrides the Grok voice sent to OpenRouter.
        raw_voice = (os.environ.get("KUREK_TTS_VOICE") or voice_id or "altair").strip().lower()
        self.voice_id = _VOICE_ALIASES.get(raw_voice, raw_voice)
        self._fallback = SystemSpeechEngine()
        self._http = requests.Session()

    def synthesize(self, text: str) -> bytes | None:
        """Return audio bytes for text: Grok voice via OpenRouter, Gemini, else None."""
        if not text.strip():
            return None
        audio = self._synthesize_openrouter(text) if self.openrouter_key else None
        if audio is None and self.gemini_key:
            audio = self._synthesize_gemini(text)
        return audio

    def _synthesize_openrouter(self, text: str) -> bytes | None:
        model = os.environ.get("KUREK_TTS_MODEL") or "x-ai/grok-voice-tts-1.0"
        try:
            resp = self._http.post(
                "https://openrouter.ai/api/v1/audio/speech",
                headers={"Authorization": f"Bearer {self.openrouter_key}"},
                json={"model": model, "input": text.strip(), "voice": self.voice_id, "response_format": "mp3"},
                timeout=12,
            )
            if resp.status_code == 200 and resp.content:
                return resp.content
            print(f"[OpenRouter TTS] HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as e:
            print(f"[OpenRouter TTS] Error: {e}")
        return None

    def _synthesize_gemini(self, text: str) -> bytes | None:
        """WAV bytes from Google directly: the last cloud voice, on the free tier."""
        voice = os.environ.get("KUREK_GEMINI_VOICE") or "Charon"
        # No style text here: Gemini reads it aloud, and rejects systemInstruction.
        body = {
            "contents": [{"parts": [{"text": text.strip()}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {
                    "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}
                },
            },
        }
        for model in _GEMINI_TTS_MODELS:
            try:
                resp = self._http.post(
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent",
                    headers={"x-goog-api-key": self.gemini_key},
                    json=body,
                    timeout=15,
                )
                if resp.status_code == 200:
                    parts = resp.json()["candidates"][0]["content"]["parts"]
                    return base64.b64decode(parts[0]["inlineData"]["data"])
                print(f"[Gemini TTS] {model} HTTP {resp.status_code}")
            except Exception as e:
                print(f"[Gemini TTS] {model} error: {e}")
        return None

    def speak(self, text: str, append: bool = False) -> None:
        if not text.strip():
            return
        audio = self.synthesize(text)
        if audio:
            _play_audio_bytes(audio, append=append)
        else:
            self._fallback.speak(text)

    def stop(self) -> None:
        try:
            from core.mpv_sink import get_mpv_sink
            get_mpv_sink().stop()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Player
# ---------------------------------------------------------------------------

class TTSPlayer:
    """Wraps an engine with blocking speak() and a streaming sentence queue."""

    def __init__(self, engine):
        self._engine = engine
        self._playing = False
        self._lock = threading.Lock()
        # Streaming queue state. _generation is bumped by stop()/begin_stream()
        # so items queued before a barge-in are dropped by the worker.
        self._queue: _queue.Queue = _queue.Queue()
        self._generation = 0
        self._stream_first = True
        self._pending = 0
        self._pending_local = 0
        self._progress = 0  # +1 per synthesis pass and per finished queue item: see progress()
        self._idle = threading.Condition(self._lock)
        self._worker: threading.Thread | None = None
        self._synth_pool = ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="kurek-tts-synth"
        )
        self.on_unvoiced: Optional[Callable[[str], None]] = None  # told about a sentence every cloud voice failed on

    @property
    def is_playing(self) -> bool:
        with self._lock:
            if self._playing or self._pending_local:
                return True
        try:
            from core.mpv_sink import get_mpv_sink
            return get_mpv_sink().is_playing()
        except Exception:
            return False

    def synthesize(self, text: str) -> bytes | None:
        """Audio bytes for text (no playback), when the engine supports it."""
        synth = getattr(self._engine, "synthesize", None)
        if synth is None or not text.strip():
            return None
        try:
            return synth(text)
        except Exception as e:
            print(f"[TTS] Synthesis error: {e}")
            return None

    def speak(
        self,
        text: str,
        on_start: Optional[Callable] = None,
        on_done: Optional[Callable] = None,
    ) -> None:
        """Synthesise and play text. BLOCKING – call from a dedicated thread.

        Bumps the generation first, so sentences still queued from an earlier
        turn cannot play after (or over) this one."""
        try:
            with self._lock:
                self._generation += 1
                self._playing = True
            if on_start:
                on_start()
            self._engine.speak(text)
        except Exception as e:
            print(f"[TTS] Error: {e}")
        finally:
            with self._lock:
                self._playing = False
            if on_done:
                on_done()

    # -- streaming queue ----------------------------------------------------

    def begin_stream(self) -> None:
        """Start a new utterance: the next queued clip replaces mpv's playlist,
        and anything still queued from an earlier turn is dropped."""
        with self._lock:
            self._generation += 1
            self._stream_first = True

    def _prefetch_synth(self, gen: int, text: str, play_local: bool, qt) -> bytes | None:
        """Run cloud synthesis on the prefetch pool while preserving turn timing."""
        with self._lock:
            if play_local and gen != self._generation:
                return None
        timing_set_current(qt)
        try:
            timing_mark("first_speak_chunk", once=True)
            audio = self.synthesize(text)
            timing_mark("tts_synth_done", once=True)
            return audio
        finally:
            timing_set_current(None)

    def enqueue(
        self,
        text: str,
        play_local: bool = True,
        on_audio: Optional[Callable[[bytes | None], None]] = None,
    ) -> None:
        """Queue a sentence. Returns immediately.

        Synthesis runs concurrently on a small prefetch pool while the single
        worker thread delivers ``on_audio`` and local playback in strict order.
        """
        if not text.strip():
            return
        qt = current_timing()
        with self._lock:
            self._pending += 1
            if play_local:
                self._pending_local += 1
            gen = self._generation
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop, name="kurek-tts", daemon=True
                )
                self._worker.start()
        future: Future[bytes | None] | None = None
        if getattr(self._engine, "synthesize", None) is not None:
            future = self._synth_pool.submit(
                self._prefetch_synth, gen, text, play_local, qt
            )
        self._queue.put((gen, text, play_local, on_audio, qt, future))

    def wait_stream(self, timeout: float = 60.0) -> bool:
        """Block until every queued sentence was synthesized and handed to the
        player. Returns False on timeout."""
        with self._idle:
            return self._idle.wait_for(lambda: self._pending == 0, timeout=timeout)

    def progress(self) -> tuple:
        """Changes whenever speech moves on: a sentence synthesized or finished, or mpv's play
        position. The same value a while apart means nothing advanced."""
        with self._lock:
            done = self._progress
        try:
            from core.mpv_sink import get_mpv_sink
            pos = get_mpv_sink().position()
        except Exception:
            pos = None
        return done, pos

    def _worker_loop(self) -> None:
        while True:
            gen, text, play_local, on_audio, qt, future = self._queue.get()
            timing_set_current(qt)  # marks made for this sentence (here and in mpv_sink) land in its turn's clock
            try:
                with self._lock:
                    stale = play_local and gen != self._generation
                if not stale:
                    self._process(gen, text, play_local, on_audio, future=future)
                elif future is not None:
                    future.cancel()
            except Exception as e:
                print(f"[TTS Queue] Error: {e}")
            finally:
                timing_set_current(None)
                with self._idle:
                    self._pending -= 1
                    if play_local:
                        self._pending_local = max(0, self._pending_local - 1)
                    self._progress += 1
                    self._idle.notify_all()

    def _process(
        self,
        gen: int,
        text: str,
        play_local: bool,
        on_audio,
        *,
        future: Future[bytes | None] | None = None,
    ) -> None:
        if future is not None:
            audio = future.result()
        else:
            timing_mark("first_speak_chunk", once=True)
            audio = self.synthesize(text)
            timing_mark("tts_synth_done", once=True)
        with self._lock:
            self._progress += 1
        if on_audio is not None:
            try:
                on_audio(audio)
            except Exception as e:
                print(f"[TTS Queue] on_audio callback error: {e}")
        if not play_local:
            return
        with self._lock:
            if gen != self._generation:
                return
            append = not self._stream_first
            self._stream_first = False
        if audio:
            _play_audio_bytes(audio, append=append)
            return
        if self.on_unvoiced is not None and getattr(self._engine, "synthesize", None) is not None:
            try:
                self.on_unvoiced(text)  # every cloud voice failed: say so instead of skipping it silently
            except Exception as e:
                print(f"[TTS Queue] on_unvoiced callback error: {e}")
        # No bytes (engine without synthesize(), or every cloud voice failed):
        # speak locally, blocking this worker. Never re-run the cloud chain here.
        with self._lock:
            self._playing = True
        engine = getattr(self._engine, "_fallback", self._engine)
        try:
            try:
                engine.speak(text, append=append)
            except TypeError:
                engine.speak(text)
        finally:
            with self._lock:
                self._playing = False

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            self._stream_first = True
        # Drop queued local sentences while preserving muted remote-audio items;
        # the worker's finally still decrements _pending for the item in flight.
        kept = []
        while True:
            try:
                item = self._queue.get_nowait()
            except _queue.Empty:
                break
            if not item[2]:
                kept.append(item)
            else:
                if len(item) > 5 and item[5] is not None:
                    item[5].cancel()
                with self._idle:
                    self._pending -= 1
                    self._pending_local = max(0, self._pending_local - 1)
                    self._idle.notify_all()
        for item in kept:
            self._queue.put(item)
        try:
            sd.stop()
        except Exception:
            pass
        if hasattr(self._engine, "stop"):
            try:
                self._engine.stop()
            except Exception:
                pass
        try:
            from core.mpv_sink import get_mpv_sink
            get_mpv_sink().stop()
        except Exception:
            pass
        with self._lock:
            self._playing = False


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def create_tts_player(config: dict) -> TTSPlayer:
    """Build a player. tts_engine: "cloud"/"grok" (default; Grok voice via OpenRouter, then Gemini)
    or "system" ("mac_say"/"say" accepted as aliases)."""
    engine_name = (config.get("tts_engine") or "cloud").lower()
    if engine_name in ("cloud", "grok"):
        engine = CloudTTSEngine(voice_id=config.get("tts_voice", "altair"))
    else:
        engine = SystemSpeechEngine(voice=config.get("tts_voice", ""))
    return TTSPlayer(engine)


_announcer: Optional[Callable[[str], bool]] = None


def set_announcer(fn: Optional[Callable[[str], bool]]) -> None:
    """The daemon registers KurekEngine.announce here once its player exists."""
    global _announcer
    _announcer = fn


def announce(text: str) -> bool:
    """Say a background message (finished job, screen comment) after any reply in progress, never over
    it. Blocks until spoken (True) or dropped (False). Without a daemon in this process it is only logged."""
    if _announcer is None:
        print(f"[Kurek Speech] (no daemon) {text}", flush=True)
        return False
    return _announcer(text)
