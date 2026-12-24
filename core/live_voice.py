"""
Native Kurek full-duplex live voice-to-voice WebSocket bridge (Option A).

Protocol (matches Android LiveVoiceSession on ``ws://<host>:<port>/live``):
  - Auth: mandatory ``Authorization: Bearer <KUREK_REMOTE_TOKEN>`` (timing-safe),
    any ``Origin`` header rejected (403 CSRF defense).
  - Client -> Server binary: PCM16 LE mono 16 kHz (20 ms = 640 bytes/frame).
  - Client -> Server JSON text: ``{"type": "barge_in"}``, ``{"type": "end_turn"}``.
  - Server -> Client binary: PCM16 LE mono 24 kHz (40 ms = 1920 bytes/frame).
  - Server -> Client JSON text:
      * ``{"type": "session.updated", "in_rate": 16000, "out_rate": 24000, "voice": "<voice>"}``
      * ``{"type": "kurek.state", "state": "listening" | "thinking" | "speaking"}``
      * ``{"type": "input_audio_buffer.speech_started"}``
      * ``{"type": "conversation.item.input_audio_transcription.completed", "transcript": "..."}``
      * ``{"type": "response.output_audio_transcript.done", "transcript": "..."}``
      * ``{"type": "kurek.tool", "name": "...", "arguments": {...}, "description": "..."}``
      * ``{"type": "error", "error": {"message": "..."}}``

All speech synthesis stays on Kurek's configured voice stack (OpenRouter Grok
voice ``altair`` then Gemini fallback) and all reasoning stays on DeepSeek-Flash.
"""
from __future__ import annotations

import collections
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import numpy as np
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.sync.server import Server, ServerConnection, serve

from core import vocabulary
from core.stt import DeepgramSTT, FallbackSTT, OpenRouterSTT, STTError, WhisperSTT
from core.tts import OrderedTTSPrefetcher
from memory.config_manager import get_remote_token

IN_RATE = 16000
IN_FRAME_MS = 20
IN_FRAME_SAMPLES = IN_RATE * IN_FRAME_MS // 1000  # 320 samples
IN_FRAME_BYTES = IN_FRAME_SAMPLES * 2             # 640 bytes

OUT_RATE = 24000
OUT_FRAME_MS = 40
OUT_FRAME_SAMPLES = OUT_RATE * OUT_FRAME_MS // 1000  # 960 samples
OUT_FRAME_BYTES = OUT_FRAME_SAMPLES * 2              # 1920 bytes

REMOTE_TOKEN_MIN_LEN = 32
DEFAULT_SILENCE_MS = 550
DEFAULT_MIN_SPEECH_MS = 250
DEFAULT_MAX_UTTERANCE_MS = 45_000
DEFAULT_PRE_ROLL_MS = 200
DEFAULT_THINKING_BARGE_IN_MS = 140
DEFAULT_SPEAKING_BARGE_IN_MS = 220
DEFAULT_SPEAKING_BARGE_IN_MULTIPLIER = 2.5

# Number of 40 ms frames sent without pacing delay to prime Android AudioTrack.
_BURST_FRAMES = 3
# Slightly under real-time (36 ms per 40 ms frame) to avoid buffer underruns
# while keeping server "speaking" state aligned with loudspeaker playback.
_FRAME_PACE_S = 0.036
_TAIL_DRAIN_S = 0.14


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def _parse_bearer_token(authorization: str | None) -> str | None:
    if authorization is None:
        return None
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return None
    token = authorization[len(prefix) :]
    if not token or token != token.strip() or any(ch.isspace() for ch in token):
        return None
    return token


def _token_is_strong(token: str | None) -> bool:
    return token is not None and len(token) >= REMOTE_TOKEN_MIN_LEN


def live_voice_enabled() -> bool:
    """True when KUREK_LIVE_VOICE is not disabled and a strong remote token is set."""
    flag = (os.environ.get("KUREK_LIVE_VOICE") or "1").strip().lower()
    if flag in ("0", "false", "no", "off", "disabled"):
        return False
    return _token_is_strong(get_remote_token())


def resolve_live_port(http_port: int = 8790) -> int:
    """Return live WebSocket port from KUREK_LIVE_PORT or ``http_port + 1``."""
    raw = (os.environ.get("KUREK_LIVE_PORT") or "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return http_port + 1


# ---------------------------------------------------------------------------
# Pure-numpy adaptive RMS + ZCR streaming VAD with echo-resilient barge-in
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class VADEvent:
    kind: str  # "none" | "barge_in" | "utterance"
    audio: bytes = b""


class StreamingVAD:
    """Pure-numpy adaptive RMS + zero-crossing VAD over 20 ms 16 kHz PCM16 frames.

    Speaker/car-echo resilience:
      - Ambient floor adapts ONLY while listening and not in speech, so Kurek's
        own speaker output never raises the quiet room floor.
      - While ``state == "thinking"``, barge-in triggers after ``thinking_barge_in_ms``
        (default 140 ms) above the normal speech threshold.
      - While ``state == "speaking"``, barge-in requires ``speaking_barge_in_multiplier``
        (default 2.5x) of the normal speech threshold for ``speaking_barge_in_ms``
        (default 220 ms) sustained speech so loudspeaker / car A2DP playback does
        not self-trigger barge-in, while direct human speech still interrupts cleanly.
    """

    def __init__(
        self,
        *,
        silence_hangover_ms: int | None = None,
        min_speech_ms: int = DEFAULT_MIN_SPEECH_MS,
        max_utterance_ms: int = DEFAULT_MAX_UTTERANCE_MS,
        pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
        thinking_barge_in_ms: int | None = None,
        speaking_barge_in_ms: int | None = None,
        speaking_barge_in_multiplier: float | None = None,
    ) -> None:
        self.silence_hangover_ms = (
            silence_hangover_ms
            if silence_hangover_ms is not None
            else _env_int("KUREK_LIVE_SILENCE_MS", DEFAULT_SILENCE_MS, minimum=100)
        )
        self.min_speech_ms = max(IN_FRAME_MS, min_speech_ms)
        self.max_utterance_ms = max(1000, max_utterance_ms)
        self.pre_roll_frames = max(1, pre_roll_ms // IN_FRAME_MS)
        self.thinking_barge_in_frames = max(
            1,
            (
                thinking_barge_in_ms
                if thinking_barge_in_ms is not None
                else _env_int("KUREK_LIVE_BARGE_IN_MS", DEFAULT_THINKING_BARGE_IN_MS, minimum=40)
            )
            // IN_FRAME_MS,
        )
        self.speaking_barge_in_frames = max(
            1,
            (
                speaking_barge_in_ms
                if speaking_barge_in_ms is not None
                else _env_int(
                    "KUREK_LIVE_SPEAKING_BARGE_IN_MS",
                    DEFAULT_SPEAKING_BARGE_IN_MS,
                    minimum=60,
                )
            )
            // IN_FRAME_MS,
        )
        self.speaking_barge_in_multiplier = (
            speaking_barge_in_multiplier
            if speaking_barge_in_multiplier is not None
            else _env_float(
                "KUREK_LIVE_SPEAKING_BARGE_IN_MULT",
                DEFAULT_SPEAKING_BARGE_IN_MULTIPLIER,
                minimum=1.0,
            )
        )

        self.ambient_floor = 0.003
        self._warmup_remaining = 10  # 200 ms room calibration
        self._pre_roll: collections.deque[bytes] = collections.deque(
            maxlen=self.pre_roll_frames
        )
        self._utterance_frames: list[bytes] = []
        self._in_speech = False
        self._onset_run = 0
        self._speech_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self._last_frame_at = 0.0
        self._barge_run = 0
        self._barge_frames: list[bytes] = []

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def reset_utterance(self, *, keep_pre_roll: bool = True) -> None:
        """Clear in-progress speech buffers while preserving ambient calibration."""
        self._utterance_frames.clear()
        self._in_speech = False
        self._onset_run = 0
        self._speech_ms = 0
        self._silence_ms = 0
        self._total_ms = 0
        self._barge_run = 0
        self._barge_frames.clear()
        if not keep_pre_roll:
            self._pre_roll.clear()

    @staticmethod
    def analyze_frame(pcm_frame: bytes) -> tuple[float, float]:
        """Return ``(rms, zcr)`` for one PCM16 LE mono frame."""
        usable = len(pcm_frame) - (len(pcm_frame) % 2)
        if usable <= 0:
            return 0.0, 0.0
        samples = np.frombuffer(pcm_frame[:usable], dtype="<i2").astype(np.float32) / 32768.0
        centered = samples - float(np.mean(samples))
        rms = float(np.sqrt(np.mean(centered * centered)))
        if centered.size < 2:
            return rms, 0.0
        zcr = float(np.mean((centered[:-1] >= 0.0) != (centered[1:] >= 0.0)))
        return rms, zcr

    def _normal_thresholds(self) -> tuple[float, float]:
        onset = max(0.006, self.ambient_floor * 2.0)
        cont = max(0.003, self.ambient_floor * 1.3)
        return onset, cont

    def _speaking_barge_threshold(self) -> float:
        onset, _ = self._normal_thresholds()
        return max(0.0375, onset * self.speaking_barge_in_multiplier)

    @staticmethod
    def _zcr_is_speech(zcr: float) -> bool:
        return 0.002 <= zcr <= 0.65

    def _emit_utterance(self) -> VADEvent:
        # Trim excessive trailing silence down to ~100 ms (5 frames) for clean STT.
        keep_tail = 5
        trailing_silence_frames = self._silence_ms // IN_FRAME_MS
        trim = max(0, trailing_silence_frames - keep_tail)
        frames = (
            self._utterance_frames[:-trim]
            if trim > 0 and trim < len(self._utterance_frames)
            else list(self._utterance_frames)
        )
        payload = b"".join(frames)
        self.reset_utterance(keep_pre_roll=False)
        return VADEvent("utterance", payload)

    def process_frame(
        self,
        pcm_frame: bytes,
        *,
        state: str = "listening",
        now: float | None = None,
    ) -> VADEvent:
        """Process one 20 ms 16 kHz PCM16 frame and return any VAD transition."""
        if not pcm_frame:
            return VADEvent("none")
        ts = time.monotonic() if now is None else now
        self._last_frame_at = ts

        rms, zcr = self.analyze_frame(pcm_frame)
        zcr_ok = self._zcr_is_speech(zcr)
        onset_thresh, cont_thresh = self._normal_thresholds()

        # While thinking or speaking, watch only for barge-in speech.
        if state in ("thinking", "speaking"):
            self._in_speech = False
            self._onset_run = 0
            self._utterance_frames.clear()
            if state == "speaking":
                barge_thresh = self._speaking_barge_threshold()
                needed_frames = self.speaking_barge_in_frames
            else:
                barge_thresh = max(0.018, onset_thresh)
                needed_frames = self.thinking_barge_in_frames

            if rms >= barge_thresh and zcr_ok:
                self._barge_run += 1
                self._barge_frames.append(pcm_frame)
                if self._barge_run >= needed_frames:
                    # Promote pre-roll + barge-in frames straight into an active
                    # listening utterance so the interrupting words are preserved.
                    seeded = list(self._pre_roll) + list(self._barge_frames)
                    self._pre_roll.clear()
                    self._barge_run = 0
                    self._barge_frames.clear()
                    self._utterance_frames = seeded
                    self._in_speech = True
                    self._speech_ms = needed_frames * IN_FRAME_MS
                    self._silence_ms = 0
                    self._total_ms = len(seeded) * IN_FRAME_MS
                    return VADEvent("barge_in")
            else:
                if self._barge_frames:
                    for frame in self._barge_frames:
                        self._pre_roll.append(frame)
                    self._barge_frames.clear()
                self._barge_run = 0
                self._pre_roll.append(pcm_frame)
            return VADEvent("none")

        # Listening state.
        self._barge_run = 0
        self._barge_frames.clear()

        if not self._in_speech:
            if rms >= onset_thresh and zcr_ok:
                self._onset_run += 1
                self._pre_roll.append(pcm_frame)
                if self._onset_run >= 3:  # 60 ms confirmed speech onset
                    self._utterance_frames = list(self._pre_roll)
                    self._pre_roll.clear()
                    self._in_speech = True
                    self._speech_ms = self._onset_run * IN_FRAME_MS
                    self._silence_ms = 0
                    self._total_ms = len(self._utterance_frames) * IN_FRAME_MS
                    self._onset_run = 0
                return VADEvent("none")

            self._onset_run = 0
            self._pre_roll.append(pcm_frame)
            # Adapt ambient noise floor while idle/listening.
            if self._warmup_remaining > 0:
                alpha = 0.35
                self._warmup_remaining -= 1
            else:
                alpha = 0.08 if rms < self.ambient_floor else 0.03
            updated = (1.0 - alpha) * self.ambient_floor + alpha * rms
            self.ambient_floor = max(0.0008, min(0.06, updated))
            return VADEvent("none")

        # Currently inside an active listening utterance.
        self._utterance_frames.append(pcm_frame)
        self._total_ms += IN_FRAME_MS

        if rms >= cont_thresh and zcr_ok:
            self._speech_ms += IN_FRAME_MS
            self._silence_ms = 0
        else:
            self._silence_ms += IN_FRAME_MS

        if self._total_ms >= self.max_utterance_ms:
            return self._emit_utterance()

        if self._silence_ms >= self.silence_hangover_ms:
            if self._speech_ms >= self.min_speech_ms:
                return self._emit_utterance()
            # Too short (transient click/cough): discard quietly.
            self.reset_utterance(keep_pre_roll=False)
        return VADEvent("none")

    def check_timeout(self, now: float | None = None) -> VADEvent:
        """Endpoint an active utterance if client audio stopped (mute/silence-gating)."""
        if not self._in_speech or self._last_frame_at <= 0.0:
            return VADEvent("none")
        ts = time.monotonic() if now is None else now
        gap_ms = (ts - self._last_frame_at) * 1000.0
        if gap_ms >= self.silence_hangover_ms:
            if self._speech_ms >= self.min_speech_ms:
                return self._emit_utterance()
            self.reset_utterance(keep_pre_roll=False)
        return VADEvent("none")

    def force_end_turn(self) -> VADEvent:
        """Flush any buffered speech immediately (manual ``end_turn``)."""
        if self._in_speech and self._utterance_frames:
            return self._emit_utterance()
        if self._onset_run > 0 and self._pre_roll:
            payload = b"".join(self._pre_roll)
            self.reset_utterance(keep_pre_roll=False)
            return VADEvent("utterance", payload)
        return VADEvent("none")


# ---------------------------------------------------------------------------
# Low-latency STT resolver (cached local faster-whisper -> engine.stt fallback)
# ---------------------------------------------------------------------------

class _CachedWhisperAdapter:
    """Thin wrapper around a cached local faster-whisper WhisperModel."""

    def __init__(self, model: Any, language: str | None = None) -> None:
        self._model = model
        self._language = language

    def transcribe(self, audio: np.ndarray, sample_rate: int = IN_RATE) -> str:
        clean = audio - float(np.mean(audio))
        peak = float(np.max(np.abs(clean))) if clean.size else 0.0
        if peak > 1e-4:
            clean = (clean / peak) * 0.95
        segments, _ = self._model.transcribe(
            clean,
            language=self._language,
            beam_size=1,
            best_of=1,
            condition_on_previous_text=False,
            vad_filter=False,
        )
        return " ".join(s.text for s in segments).strip()


class LiveSTTResolver:
    """Use Kurek's configured engine.stt by default (OpenRouter whisper-large-v3-turbo,
    which handles deep voices and non-native accents much better than local base.en).

    Set ``KUREK_LIVE_LOCAL_STT=1`` to prefer a cached local faster-whisper model
    ahead of ``engine.stt``."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._lock = threading.Lock()
        self._local_checked = False
        self._local_stt: Any = None

    def _try_load_cached_local(self) -> Any:
        if self._local_checked:
            return self._local_stt
        with self._lock:
            if self._local_checked:
                return self._local_stt
            self._local_checked = True
            flag = (os.environ.get("KUREK_LIVE_LOCAL_STT") or "0").strip().lower()
            if flag not in ("1", "true", "yes", "on"):
                return None

            engine_stt = getattr(self._engine, "stt", None)
            # Only attempt disk-cached faster-whisper when engine.stt is a real
            # cloud STT (never override an already-local WhisperSTT or a test mock).
            if not isinstance(engine_stt, (FallbackSTT, OpenRouterSTT, DeepgramSTT)):
                return None

            model_name = (os.environ.get("KUREK_WHISPER_MODEL") or "base.en").strip()
            lang_raw = (os.environ.get("KUREK_STT_LANGUAGE") or "").strip().lower()
            language = None if lang_raw in ("", "auto") else lang_raw

            try:
                from faster_whisper import WhisperModel
            except ImportError:
                return None

            device, compute = "cpu", "int8"
            try:
                import torch
                if torch.cuda.is_available():
                    device, compute = "cuda", "float16"
            except ImportError:
                pass

            try:
                model = WhisperModel(
                    model_name,
                    device=device,
                    compute_type=compute,
                    local_files_only=True,
                )
                self._local_stt = _CachedWhisperAdapter(model, language=language)
                print(
                    f"[Kurek LiveVoice] Using cached local faster-whisper '{model_name}' ({device})",
                    flush=True,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                print(
                    f"[Kurek LiveVoice] Local faster-whisper '{model_name}' not cached "
                    f"({exc}); using engine.stt",
                    flush=True,
                )
                self._local_stt = None
            return self._local_stt

    def transcribe(self, pcm16_bytes: bytes) -> str:
        """Transcribe 16 kHz PCM16 LE mono bytes and apply ``vocabulary.correct``."""
        usable = len(pcm16_bytes) - (len(pcm16_bytes) % 2)
        if usable <= 0:
            return ""
        audio_f32 = (
            np.frombuffer(pcm16_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0
        )

        engine_stt = getattr(self._engine, "stt", None)
        local = self._try_load_cached_local()
        transcript = ""

        if local is not None:
            try:
                transcript = local.transcribe(audio_f32, sample_rate=IN_RATE)
                return vocabulary.correct(transcript)
            except (STTError, OSError, RuntimeError, ValueError) as exc:
                print(
                    f"[Kurek LiveVoice] Local Whisper failed ({exc}); falling back to engine.stt",
                    flush=True,
                )

        if engine_stt is None:
            raise STTError("Speech recognition is not available.")

        if isinstance(engine_stt, WhisperSTT) or hasattr(engine_stt, "transcribe"):
            transcript = engine_stt.transcribe(audio_f32, sample_rate=IN_RATE)
        else:
            raise STTError("Speech recognition engine has no transcribe method.")

        return vocabulary.correct(transcript)


# ---------------------------------------------------------------------------
# Per-connection full-duplex session
# ---------------------------------------------------------------------------

def _voice_name_for_engine(engine: Any) -> str:
    tts_player = getattr(engine, "tts", None)
    tts_engine = getattr(tts_player, "_engine", None)
    voice = getattr(tts_engine, "voice_id", None)
    if isinstance(voice, str) and voice.strip():
        return voice.strip().lower()
    return (os.environ.get("KUREK_TTS_VOICE") or "altair").strip().lower()


def _pace_enabled() -> bool:
    flag = (os.environ.get("KUREK_LIVE_PACE") or "1").strip().lower()
    return flag not in ("0", "false", "no", "off")


class LiveVoiceSession:
    """Full-duplex voice session for a single authenticated WebSocket connection."""

    def __init__(
        self,
        engine: Any,
        ws: ServerConnection,
        *,
        stt_resolver: LiveSTTResolver | None = None,
        vad: StreamingVAD | None = None,
        pace_audio: bool | None = None,
    ) -> None:
        self._engine = engine
        self._ws = ws
        self._stt = stt_resolver or LiveSTTResolver(engine)
        self._vad = vad or StreamingVAD()
        self._pace_audio = _pace_enabled() if pace_audio is None else pace_audio

        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._closed = threading.Event()
        self._state = "listening"

        self._turn_seq = 0
        self._active_cancel: threading.Event | None = None
        self._active_prefetcher: OrderedTTSPrefetcher | None = None
        self._rx_pcm_buf = bytearray()
        self._rx_frames = 0
        self._rx_max_rms = 0.0
        self._window_max_rms = 0.0
        self._utterances_seen = 0

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    def _send_json(self, payload: dict[str, Any]) -> bool:
        if self._closed.is_set():
            return False
        raw = json.dumps(payload, ensure_ascii=False)
        with self._send_lock:
            if self._closed.is_set():
                return False
            try:
                self._ws.send(raw)
                return True
            except (ConnectionClosed, OSError):
                self._closed.set()
                return False

    def _send_bytes(
        self,
        data: bytes,
        *,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        if self._closed.is_set() or not data:
            return False
        with self._send_lock:
            if self._closed.is_set():
                return False
            if cancel_event is not None and cancel_event.is_set():
                return False
            try:
                self._ws.send(data)
                return True
            except (ConnectionClosed, OSError):
                self._closed.set()
                return False

    def _set_state(
        self,
        new_state: str,
        *,
        force: bool = False,
        turn_id: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        with self._state_lock:
            if turn_id is not None and self._turn_seq != turn_id:
                return
            if cancel_event is not None and cancel_event.is_set():
                return
            if not force and self._state == new_state:
                return
            self._state = new_state
        self._send_json({"type": "kurek.state", "state": new_state})

    def _send_error(self, message: str) -> None:
        self._send_json({"type": "error", "error": {"message": message}})

    def _cancel_active_turn(self) -> None:
        with self._state_lock:
            cancel = self._active_cancel
            prefetcher = self._active_prefetcher
            self._active_cancel = None
            self._active_prefetcher = None
        if cancel is not None:
            cancel.set()
        if prefetcher is not None:
            prefetcher.cancel()

    def _trigger_barge_in(self, *, reset_vad: bool) -> None:
        self._cancel_active_turn()
        self._send_json({"type": "input_audio_buffer.speech_started"})
        if reset_vad:
            self._vad.reset_utterance(keep_pre_roll=False)
        self._set_state("listening")

    def _start_turn(self, pcm_bytes: bytes) -> None:
        if self._closed.is_set() or not pcm_bytes:
            return
        self._utterances_seen += 1
        dur_ms = int(len(pcm_bytes) / (IN_RATE * 2) * 1000)
        print(
            f"[Kurek LiveVoice] Utterance #{self._utterances_seen} ({dur_ms} ms, "
            f"ambient={self._vad.ambient_floor:.4f})",
            flush=True,
        )
        self._cancel_active_turn()
        cancel_event = threading.Event()
        with self._state_lock:
            self._turn_seq += 1
            turn_id = self._turn_seq
            self._active_cancel = cancel_event
            self._state = "thinking"
        self._send_json({"type": "kurek.state", "state": "thinking"})
        threading.Thread(
            target=self._run_turn,
            args=(pcm_bytes, cancel_event, turn_id),
            name=f"kurek-live-turn-{turn_id}",
            daemon=True,
        ).start()

    def _sanitize(self, text: str) -> str:
        fn = getattr(self._engine, "sanitize_text_for_speech", None)
        if callable(fn):
            cleaned = fn(text)
            return str(cleaned) if cleaned else ""
        return text.strip()

    def _synthesize_bytes(self, text: str) -> bytes | None:
        fn = getattr(self._engine, "synthesize_speech_bytes", None)
        if callable(fn):
            out = fn(text)
            return out if isinstance(out, bytes) else None
        tts = getattr(self._engine, "tts", None)
        synth = getattr(tts, "synthesize", None)
        if callable(synth):
            out = synth(text)
            return out if isinstance(out, bytes) else None
        return None

    def _stream_pcm_chunks(
        self,
        prefetcher: OrderedTTSPrefetcher,
        cancel_event: threading.Event,
        turn_id: int,
    ) -> bool:
        """Read ordered 24 kHz PCM clips from prefetcher and send 40 ms frames."""
        spoke_any = False
        frames_sent = 0
        for _text, pcm_bytes in prefetcher.iter_results():
            if cancel_event.is_set() or self._closed.is_set():
                return spoke_any
            if not pcm_bytes:
                continue
            if not spoke_any:
                spoke_any = True
                self._set_state("speaking", turn_id=turn_id, cancel_event=cancel_event)

            view = memoryview(pcm_bytes)
            for offset in range(0, len(view), OUT_FRAME_BYTES):
                if cancel_event.is_set() or self._closed.is_set():
                    return spoke_any
                chunk = bytes(view[offset : offset + OUT_FRAME_BYTES])
                if not self._send_bytes(chunk, cancel_event=cancel_event):
                    return spoke_any
                frames_sent += 1
                if self._pace_audio and frames_sent > _BURST_FRAMES:
                    if cancel_event.wait(_FRAME_PACE_S):
                        return spoke_any

        if spoke_any and self._pace_audio and not cancel_event.is_set() and not self._closed.is_set():
            cancel_event.wait(_TAIL_DRAIN_S)
        return spoke_any

    def _run_turn(
        self,
        pcm_bytes: bytes,
        cancel_event: threading.Event,
        turn_id: int,
    ) -> None:
        prefetcher: OrderedTTSPrefetcher | None = None
        pcm_thread: threading.Thread | None = None
        try:
            # 1. Speech-to-Text
            try:
                transcript = self._stt.transcribe(pcm_bytes).strip()
            except (STTError, OSError, RuntimeError, ValueError) as exc:
                if not cancel_event.is_set() and not self._closed.is_set():
                    self._send_error(f"Speech recognition failed: {exc}")
                return

            if cancel_event.is_set() or self._closed.is_set():
                return

            if not transcript:
                print("[Kurek LiveVoice] STT returned empty transcript", flush=True)
                return

            print(f"[Kurek LiveVoice] User: {transcript}", flush=True)
            self._send_json(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": transcript,
                }
            )

            # 2. Concurrent ordered TTS prefetcher + PCM 24 kHz sender thread
            prefetcher = OrderedTTSPrefetcher(
                self._synthesize_bytes,
                max_workers=3,
                cancel_event=cancel_event,
                decode_pcm_rate=OUT_RATE,
            )
            with self._state_lock:
                if self._turn_seq != turn_id or cancel_event.is_set():
                    prefetcher.cancel()
                    return
                self._active_prefetcher = prefetcher

            pcm_thread = threading.Thread(
                target=self._stream_pcm_chunks,
                args=(prefetcher, cancel_event, turn_id),
                name=f"kurek-live-pcm-{turn_id}",
                daemon=True,
            )
            pcm_thread.start()

            # 3. Run DeepSeek-Flash brain with first-clause flushing & per-turn cancel
            enqueued_any = False
            final_reply = ""

            def _on_event(ev: dict[str, Any]) -> None:
                nonlocal enqueued_any, final_reply
                if cancel_event.is_set() or self._closed.is_set():
                    return
                ev_type = ev.get("type")
                if ev_type == "tool":
                    args = ev.get("arguments")
                    self._send_json(
                        {
                            "type": "kurek.tool",
                            "name": str(ev.get("name") or ""),
                            "arguments": args if isinstance(args, dict) else {},
                            "description": str(ev.get("description") or ""),
                        }
                    )
                elif ev_type == "sentence":
                    raw_sent = str(ev.get("sentence") or "").strip()
                    clean = self._sanitize(raw_sent)
                    if clean and prefetcher is not None:
                        enqueued_any = True
                        prefetcher.submit(clean)
                elif ev_type == "done":
                    final_reply = str(ev.get("reply") or "").strip()
                    if final_reply and not enqueued_any and prefetcher is not None:
                        clean = self._sanitize(final_reply)
                        if clean:
                            enqueued_any = True
                            prefetcher.submit(clean)
                    if final_reply:
                        self._send_json(
                            {
                                "type": "response.output_audio_transcript.done",
                                "transcript": final_reply,
                            }
                        )
                elif ev_type == "error":
                    msg = str(ev.get("error") or "Unknown error")
                    self._send_error(msg)

            self._engine.handle_text_query(
                transcript,
                callback=_on_event,
                mute_speaker=True,
                remote=True,
                stream_audio=False,
                cancel_event=cancel_event,
                first_clause=True,
            )
        except Exception as exc:  # noqa: BLE001 — isolate turn errors from WebSocket server
            if not cancel_event.is_set() and not self._closed.is_set():
                print(f"[Kurek LiveVoice] Turn error: {exc}", flush=True)
                self._send_error(f"Live turn failed: {exc}")
        finally:
            if prefetcher is not None:
                if cancel_event.is_set() or self._closed.is_set():
                    prefetcher.cancel()
                else:
                    prefetcher.close()
            if pcm_thread is not None:
                pcm_thread.join(timeout=30.0)
            should_listen = False
            with self._state_lock:
                if self._turn_seq == turn_id:
                    self._active_cancel = None
                    self._active_prefetcher = None
                    if not self._closed.is_set():
                        should_listen = True
            if should_listen:
                self._set_state("listening")

    def _handle_text_message(self, text: str) -> None:
        try:
            payload = json.loads(text)
        except ValueError:
            self._send_error("Invalid JSON control message")
            return
        if not isinstance(payload, dict):
            return
        msg_type = payload.get("type")
        if msg_type == "barge_in":
            self._trigger_barge_in(reset_vad=True)
        elif msg_type == "end_turn":
            ev = self._vad.force_end_turn()
            if ev.kind == "utterance" and ev.audio:
                self._start_turn(ev.audio)

    def _handle_binary_audio(self, data: bytes) -> None:
        if not data:
            return
        self._rx_pcm_buf.extend(data)
        while len(self._rx_pcm_buf) >= IN_FRAME_BYTES:
            frame = bytes(self._rx_pcm_buf[:IN_FRAME_BYTES])
            del self._rx_pcm_buf[:IN_FRAME_BYTES]
            self._rx_frames += 1
            rms, _ = self._vad.analyze_frame(frame)
            if rms > self._rx_max_rms:
                self._rx_max_rms = rms
            if rms > self._window_max_rms:
                self._window_max_rms = rms
            if self._rx_frames == 25 or (self._rx_frames % 250 == 0 and self.state == "listening"):
                onset, _ = self._vad._normal_thresholds()
                print(
                    f"[Kurek LiveVoice] Audio stats frames={self._rx_frames} "
                    f"window_max_rms={self._window_max_rms:.4f} "
                    f"ambient={self._vad.ambient_floor:.4f} onset={onset:.4f} "
                    f"in_speech={self._vad.in_speech}",
                    flush=True,
                )
                self._window_max_rms = 0.0
            ev = self._vad.process_frame(frame, state=self.state)
            if ev.kind == "barge_in":
                print("[Kurek LiveVoice] Barge-in detected", flush=True)
                # Keep VAD's newly seeded interrupting utterance intact.
                self._trigger_barge_in(reset_vad=False)
            elif ev.kind == "utterance" and ev.audio:
                self._start_turn(ev.audio)

    def run(self) -> None:
        """Serve the WebSocket connection until closed."""
        peer = getattr(self._ws, "remote_address", None)
        voice = _voice_name_for_engine(self._engine)
        print(f"[Kurek LiveVoice] Client connected from {peer} (voice={voice})", flush=True)
        self._send_json(
            {
                "type": "session.updated",
                "in_rate": IN_RATE,
                "out_rate": OUT_RATE,
                "voice": voice,
            }
        )
        self._set_state("listening", force=True)

        try:
            while not self._closed.is_set():
                try:
                    msg = self._ws.recv(timeout=0.1)
                except TimeoutError:
                    ev = self._vad.check_timeout()
                    if ev.kind == "utterance" and ev.audio:
                        self._start_turn(ev.audio)
                    continue
                except ConnectionClosed:
                    break

                if isinstance(msg, bytes):
                    self._handle_binary_audio(msg)
                elif isinstance(msg, str):
                    self._handle_text_message(msg)
        finally:
            self._closed.set()
            self._cancel_active_turn()
            print(
                f"[Kurek LiveVoice] Client disconnected from {peer} "
                f"(frames={self._rx_frames}, max_rms={self._rx_max_rms:.4f}, "
                f"utterances={self._utterances_seen})",
                flush=True,
            )


# ---------------------------------------------------------------------------
# Multi-host WebSocket server manager (loopback + Tailscale rebind support)
# ---------------------------------------------------------------------------

def validate_live_request(connection: ServerConnection, request: Request) -> Response | None:
    """Validate path, CSRF Origin absence, and timing-safe Bearer token."""
    raw_path = request.path.split("?", 1)[0]
    if raw_path not in ("/live", "/live/"):
        return connection.respond(HTTPStatus.NOT_FOUND, "Not Found\n")

    if request.headers.get("Origin") is not None:
        return connection.respond(
            HTTPStatus.FORBIDDEN,
            "Forbidden: Origin header is not permitted\n",
        )

    configured = get_remote_token()
    if not _token_is_strong(configured):
        return connection.respond(
            HTTPStatus.UNAUTHORIZED,
            "Unauthorized: remote token not configured\n",
        )

    provided = _parse_bearer_token(request.headers.get("Authorization"))
    if provided is None or configured is None or not hmac.compare_digest(provided, configured):
        return connection.respond(
            HTTPStatus.UNAUTHORIZED,
            "Unauthorized: invalid or missing token\n",
        )
    return None


class LiveVoiceManager:
    """Runs sync WebSocket servers on the same hosts as Kurek's HTTP server."""

    def __init__(
        self,
        engine: Any,
        port: int = 8791,
        *,
        pace_audio: bool | None = None,
    ) -> None:
        self._engine = engine
        self.port = port
        self._pace_audio = pace_audio
        self._stt_resolver = LiveSTTResolver(engine)
        self._lock = threading.Lock()
        self._servers: dict[str, Server] = {}
        self._threads: list[threading.Thread] = []
        self._active_calls = 0

    def in_call(self) -> bool:
        with self._lock:
            return self._active_calls > 0

    def _handle_connection(self, ws: ServerConnection) -> None:
        session = LiveVoiceSession(
            self._engine,
            ws,
            stt_resolver=self._stt_resolver,
            pace_audio=self._pace_audio,
        )
        with self._lock:
            self._active_calls += 1
        try:
            session.run()
        finally:
            with self._lock:
                self._active_calls -= 1

    def bind_host(self, host: str) -> bool:
        """Bind a WebSocket server on ``host:self.port`` in a daemon thread."""
        with self._lock:
            if host in self._servers:
                return False
            server = serve(
                self._handle_connection,
                host,
                self.port,
                process_request=validate_live_request,
                ping_interval=20,
                ping_timeout=20,
                max_size=262144,
                compression=None,
            )
            actual_port = int(server.socket.getsockname()[1])
            thread = threading.Thread(
                target=server.serve_forever,
                name=f"kurek-live-{host}:{actual_port}",
                daemon=True,
            )
            thread.start()
            self._servers[host] = server
            self._threads.append(thread)
        print(
            f"[Kurek LiveVoice] Listening at ws://{host}:{actual_port}/live",
            flush=True,
        )
        return True

    def actual_port(self, host: str) -> int | None:
        with self._lock:
            srv = self._servers.get(host)
            if srv is None:
                return None
            return int(srv.socket.getsockname()[1])

    @property
    def bound_hosts(self) -> set[str]:
        with self._lock:
            return set(self._servers.keys())

    def shutdown(self) -> None:
        with self._lock:
            servers = list(self._servers.values())
            self._servers.clear()
            threads = list(self._threads)
            self._threads.clear()
        for srv in servers:
            try:
                srv.shutdown()
            except OSError:
                pass
        for t in threads:
            t.join(timeout=2.0)
