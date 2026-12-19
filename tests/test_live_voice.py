"""Unit & integration tests for Kurek native live voice-to-voice backend (Option A)."""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import base64  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import math  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import wave  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from websockets.exceptions import InvalidStatus  # noqa: E402
from websockets.sync.client import connect  # noqa: E402

import core.live_voice as lv  # noqa: E402
import core.tts as tts_mod  # noqa: E402
import kurek_daemon as daemon  # noqa: E402
from core.stt import OpenRouterSTT  # noqa: E402
from tests.test_stream_errors import _make_lite_engine  # noqa: E402

STRONG_TOKEN = "k" * 40


def _tone_pcm16(
    duration_ms: int,
    *,
    rate: int = lv.IN_RATE,
    freq_hz: float = 440.0,
    amp: float = 0.25,
) -> bytes:
    """Generate a deterministic PCM16 LE mono sine wave."""
    n = rate * duration_ms // 1000
    t = np.arange(n, dtype=np.float32) / float(rate)
    sig = amp * np.sin(2.0 * math.pi * freq_hz * t)
    return (np.clip(sig, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def _silence_pcm16(duration_ms: int, *, rate: int = lv.IN_RATE) -> bytes:
    return b"\x00\x00" * (rate * duration_ms // 1000)


def _wav_bytes(
    duration_ms: int = 120,
    *,
    rate: int = 16000,
    channels: int = 1,
    freq_hz: float = 440.0,
    amp: float = 0.3,
) -> bytes:
    pcm = _tone_pcm16(duration_ms, rate=rate, freq_hz=freq_hz, amp=amp)
    if channels == 2:
        mono = np.frombuffer(pcm, dtype="<i2")
        pcm = np.column_stack([mono, mono]).reshape(-1).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _frames_20ms(pcm: bytes) -> list[bytes]:
    return [
        pcm[i : i + lv.IN_FRAME_BYTES]
        for i in range(0, len(pcm) - (len(pcm) % lv.IN_FRAME_BYTES), lv.IN_FRAME_BYTES)
    ]


# ---------------------------------------------------------------------------
# 1. StreamingVAD unit tests
# ---------------------------------------------------------------------------

def test_vad_quiet_room_never_triggers() -> None:
    vad = lv.StreamingVAD(silence_hangover_ms=550)
    low_noise = _tone_pcm16(20, freq_hz=300.0, amp=0.004)
    for _ in range(100):
        ev = vad.process_frame(low_noise, state="listening")
        assert ev.kind == "none"
    assert not vad.in_speech


def test_vad_speech_detection_preroll_and_endpointing(monkeypatch) -> None:
    monkeypatch.setenv("KUREK_LIVE_SILENCE_MS", "400")
    vad = lv.StreamingVAD()
    assert vad.silence_hangover_ms == 400

    # Warm up quiet room + pre-roll (12 frames = 240 ms)
    quiet = _tone_pcm16(20, freq_hz=250.0, amp=0.003)
    for _ in range(12):
        assert vad.process_frame(quiet, state="listening").kind == "none"

    # Speak for 360 ms (18 frames)
    speech = _tone_pcm16(20, freq_hz=440.0, amp=0.20)
    for _ in range(18):
        assert vad.process_frame(speech, state="listening").kind == "none"
    assert vad.in_speech

    # Silence hangover (400 ms = 20 frames) -> emits utterance on frame 20
    emitted = None
    for _ in range(25):
        ev = vad.process_frame(quiet, state="listening")
        if ev.kind == "utterance":
            emitted = ev
            break
    assert emitted is not None
    # Contains pre-roll + speech + kept tail (> speech alone of 18 * 640 bytes)
    assert len(emitted.audio) > 18 * lv.IN_FRAME_BYTES
    assert not vad.in_speech


def test_vad_discards_short_transient_click() -> None:
    vad = lv.StreamingVAD(silence_hangover_ms=200, min_speech_ms=250)
    quiet = _silence_pcm16(20)
    for _ in range(10):
        vad.process_frame(quiet, state="listening")
    # 100 ms burst (< 250 ms min_speech_ms)
    burst = _tone_pcm16(20, freq_hz=500.0, amp=0.25)
    for _ in range(5):
        assert vad.process_frame(burst, state="listening").kind == "none"
    # Followed by silence -> should discard, never emit utterance
    for _ in range(20):
        assert vad.process_frame(quiet, state="listening").kind == "none"
    assert not vad.in_speech


def test_vad_rejects_dc_rumble_and_high_freq_static() -> None:
    vad = lv.StreamingVAD()
    # Alternating +10000 / -10000 every sample -> ZCR = 1.0 (> 0.55)
    static = np.array([10000, -10000] * (lv.IN_FRAME_SAMPLES // 2), dtype="<i2").tobytes()
    for _ in range(20):
        assert vad.process_frame(static, state="listening").kind == "none"
    assert not vad.in_speech

    # Pure constant DC -> centered RMS = 0.0
    dc = np.full(lv.IN_FRAME_SAMPLES, 12000, dtype="<i2").tobytes()
    for _ in range(20):
        assert vad.process_frame(dc, state="listening").kind == "none"
    assert not vad.in_speech


def test_vad_thinking_barge_in_at_140ms() -> None:
    vad = lv.StreamingVAD(thinking_barge_in_ms=140)
    quiet = _silence_pcm16(20)
    for _ in range(10):
        vad.process_frame(quiet, state="listening")

    speech = _tone_pcm16(20, freq_hz=440.0, amp=0.12)
    # 6 frames (120 ms) is not enough
    for _ in range(6):
        assert vad.process_frame(speech, state="thinking").kind == "none"
    # 7th frame (140 ms) triggers barge_in and seeds listening utterance
    ev = vad.process_frame(speech, state="thinking")
    assert ev.kind == "barge_in"
    assert vad.in_speech


def test_vad_speaking_barge_in_echo_resilient() -> None:
    vad = lv.StreamingVAD(speaking_barge_in_ms=220, speaking_barge_in_multiplier=2.5)
    quiet = _tone_pcm16(20, freq_hz=250.0, amp=0.003)
    for _ in range(12):
        vad.process_frame(quiet, state="listening")

    # Moderate speaker echo (amp 0.03 -> RMS ~0.021, above normal onset 0.015
    # but below 2.5x speaking threshold 0.0375): must NEVER self-trigger!
    echo = _tone_pcm16(20, freq_hz=400.0, amp=0.03)
    for _ in range(40):
        assert vad.process_frame(echo, state="speaking").kind == "none"

    # Loud direct human speech (amp 0.25 -> RMS ~0.177): needs >= 220 ms (11 frames)
    loud = _tone_pcm16(20, freq_hz=440.0, amp=0.25)
    for _ in range(10):
        assert vad.process_frame(loud, state="speaking").kind == "none"
    ev = vad.process_frame(loud, state="speaking")
    assert ev.kind == "barge_in"
    assert vad.in_speech


def test_vad_max_utterance_and_force_end_turn() -> None:
    vad = lv.StreamingVAD(max_utterance_ms=1000, pre_roll_ms=100)
    speech = _tone_pcm16(20, freq_hz=440.0, amp=0.2)
    emitted = None
    for _ in range(60):
        ev = vad.process_frame(speech, state="listening")
        if ev.kind == "utterance":
            emitted = ev
            break
    assert emitted is not None and len(emitted.audio) > 0

    # Manual force_end_turn flushes buffered speech immediately
    for _ in range(6):
        vad.process_frame(speech, state="listening")
    forced = vad.force_end_turn()
    assert forced.kind == "utterance" and len(forced.audio) >= 6 * lv.IN_FRAME_BYTES


# ---------------------------------------------------------------------------
# 2. PCM24k decode & OrderedTTSPrefetcher tests
# ---------------------------------------------------------------------------

def test_decode_wav_to_pcm24k_pure_python_fallback(monkeypatch) -> None:
    monkeypatch.setattr(tts_mod.shutil, "which", lambda _name: None)
    wav_16k = _wav_bytes(100, rate=16000, channels=1)
    pcm = tts_mod.decode_audio_to_pcm24k(wav_16k, target_rate=24000)
    # 100 ms at 24 kHz mono PCM16 = 2400 samples = 4800 bytes
    assert len(pcm) == 4800
    assert np.max(np.abs(np.frombuffer(pcm, dtype="<i2"))) > 1000

    # Stereo 48 kHz -> mono 24 kHz
    wav_48k_stereo = _wav_bytes(100, rate=48000, channels=2)
    pcm_stereo = tts_mod.decode_audio_to_pcm24k(wav_48k_stereo, target_rate=24000)
    assert len(pcm_stereo) == 4800


def test_decode_audio_to_pcm24k_ffmpeg_wav_and_mp3() -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    wav_16k = _wav_bytes(100, rate=16000, channels=1)
    pcm_from_wav = tts_mod.decode_audio_to_pcm24k(wav_16k, target_rate=24000)
    assert 4400 <= len(pcm_from_wav) <= 5200

    # Encode WAV -> MP3 via ffmpeg, then decode back to PCM24k
    mp3_proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-f", "mp3", "pipe:1"],
        input=wav_16k,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert mp3_proc.returncode == 0 and mp3_proc.stdout
    pcm_from_mp3 = tts_mod.decode_audio_to_pcm24k(mp3_proc.stdout, target_rate=24000)
    assert len(pcm_from_mp3) > 3000 and len(pcm_from_mp3) % 2 == 0
    assert tts_mod.decode_audio_to_pcm24k(b"") == b""


def test_ordered_tts_prefetcher_concurrent_and_strict_order() -> None:
    delays = {"First.": 0.16, "Second.": 0.02, "Third.": 0.02}
    finished_order: list[str] = []

    def synth(text: str) -> bytes:
        time.sleep(delays[text])
        finished_order.append(text)
        return text.encode("utf-8")

    t0 = time.monotonic()
    pf = tts_mod.OrderedTTSPrefetcher(synth, max_workers=3)
    for s in ("First.", "Second.", "Third."):
        pf.submit(s)
    pf.close()
    got = list(pf.iter_results())
    elapsed = time.monotonic() - t0

    assert got == [("First.", b"First."), ("Second.", b"Second."), ("Third.", b"Third.")]
    # Second/Third finished before First, proving concurrent prefetch
    assert finished_order[0] in ("Second.", "Third.")
    assert elapsed < 0.28


def test_ordered_tts_prefetcher_cancel_aborts() -> None:
    cancel = threading.Event()
    started = threading.Event()
    calls: list[str] = []

    def synth(text: str) -> bytes:
        calls.append(text)
        started.set()
        cancel.wait(5.0)
        return b"audio"

    pf = tts_mod.OrderedTTSPrefetcher(synth, max_workers=1, cancel_event=cancel)
    pf.submit("One.")
    pf.submit("Two.")
    pf.close()
    assert started.wait(2.0)
    pf.cancel()
    assert list(pf.iter_results()) == []
    assert calls == ["One."]


# ---------------------------------------------------------------------------
# 3. First-clause splitting, per-turn cancel_event, and SSE separate audio
# ---------------------------------------------------------------------------

def test_pop_first_clause_rules() -> None:
    # >= 7 words before comma -> pops immediately
    chunk, rest = daemon.pop_first_clause(
        "Here is what I found for you today, the service is healthy."
    )
    assert chunk == "Here is what I found for you today,"
    assert rest == "the service is healthy."

    # < 7 words before comma -> skipped, waits for next valid boundary
    chunk2, rest2 = daemon.pop_first_clause(
        "Well, here is what I found on your system today; everything is fine."
    )
    assert chunk2 == "Well, here is what I found on your system today;"
    assert rest2 == "everything is fine."

    # Short sentence before any long clause -> sentence wins
    chunk3, rest3 = daemon.pop_first_clause("All good. More details follow, right here.")
    assert chunk3 == "All good."
    assert rest3 == "More details follow, right here."


def test_stream_deepseek_first_clause_splits_first_only_and_cancels(monkeypatch) -> None:
    tokens = [
        {"type": "token", "token": "Here is what I found on the server, "},
        {"type": "token", "token": "the build passed, and tests are green. "},
        {"type": "token", "token": "Next sentence, with a comma, finishes here."},
        {"type": "done"},
    ]
    monkeypatch.setattr(daemon, "stream_deepseek", lambda **_kw: iter(tokens))

    evs = list(daemon._stream_deepseek_first_clause(messages=[]))
    sents = [e["sentence"] for e in evs if e["type"] == "sentence"]
    assert sents == [
        "Here is what I found on the server,",
        "the build passed, and tests are green.",
        "Next sentence, with a comma, finishes here.",
    ]

    # Mid-stream cancel stops immediately
    cancel = threading.Event()

    def slow_tokens(**_kw):
        yield {"type": "token", "token": "Hello "}
        cancel.set()
        yield {"type": "token", "token": "world."}
        yield {"type": "done"}

    monkeypatch.setattr(daemon, "stream_deepseek", slow_tokens)
    assert list(daemon._stream_deepseek_first_clause(messages=[], cancel_event=cancel)) == []


def test_per_turn_cancel_event_cancels_muted_query_without_touching_local(monkeypatch, tmp_path) -> None:
    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    cancel = threading.Event()
    yielded_first = threading.Event()

    def slow_stream(**_kw):
        yield {"type": "sentence", "sentence": "Part one."}
        yielded_first.set()
        assert cancel.wait(5.0)
        yield {"type": "sentence", "sentence": "Part two should not run."}
        yield {"type": "done", "full_content": "Part one. Part two should not run."}

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", slow_stream)
    events: list[dict] = []

    t = threading.Thread(
        target=engine.handle_text_query,
        kwargs={
            "user_prompt": "tell me a story",
            "callback": events.append,
            "mute_speaker": True,
            "remote": True,
            "cancel_event": cancel,
        },
    )
    t.start()
    assert yielded_first.wait(5.0)
    cancel.set()
    t.join(5.0)
    assert not t.is_alive()
    assert engine._cancel_requested is False
    sentences = [e["sentence"] for e in events if e["type"] == "sentence"]
    assert sentences == ["Part one."]


def test_queue_sentence_emits_sentence_immediately_and_separate_audio(monkeypatch, tmp_path) -> None:
    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    gate = threading.Event()
    events: list[dict] = []

    class _DelayedTTS:
        is_playing = False

        def begin_stream(self) -> None:
            pass

        def enqueue(self, text: str, play_local: bool = True, on_audio=None) -> None:
            def _deliver():
                gate.wait(5.0)
                if on_audio:
                    on_audio(b"MP3BYTES")

            threading.Thread(target=_deliver, daemon=True).start()

        def wait_stream(self, timeout: float = 60.0) -> bool:
            return gate.is_set()

        def synthesize(self, text: str):
            return b"MP3BYTES"

        def speak(self, text: str) -> None:
            pass

        def stop(self) -> None:
            pass

    engine.tts = _DelayedTTS()
    engine._queue_sentence(
        "Hello phone.", "Hello phone.", 0, mute_speaker=True, callback=events.append, stream_audio=True
    )
    # Sentence text arrives BEFORE TTS completes!
    assert events == [{"type": "sentence", "sentence": "Hello phone."}]
    gate.set()
    deadline = time.monotonic() + 2.0
    while len(events) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events[1] == {
        "type": "audio",
        "audio": base64.b64encode(b"MP3BYTES").decode("utf-8"),
    }


# ---------------------------------------------------------------------------
# 4. Offline STT fallback & config helpers
# ---------------------------------------------------------------------------

def test_live_stt_resolver_falls_back_gracefully_when_whisper_uncached(monkeypatch, tmp_path) -> None:
    # Point vocabulary file to a temp dict to verify vocabulary.correct() runs
    vocab_file = tmp_path / "dictionary.json"
    vocab_file.write_text(
        json.dumps({"replacements": [{"original": "no days idle", "with": "nodaysidle"}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KUREK_VOCAB_FILE", str(vocab_file))

    cloud_stt = OpenRouterSTT(api_key="test-key")
    monkeypatch.setattr(cloud_stt, "transcribe", lambda audio, sample_rate=16000: "check no days idle")

    # Default (KUREK_LIVE_LOCAL_STT unset/0) uses engine.stt directly and applies vocab
    engine = SimpleNamespace(stt=cloud_stt)
    resolver_default = lv.LiveSTTResolver(engine)
    assert resolver_default.transcribe(_tone_pcm16(100)) == "check nodaysidle"

    # Opt-in KUREK_LIVE_LOCAL_STT=1 falls back to engine.stt if faster-whisper is uncached
    monkeypatch.setenv("KUREK_LIVE_LOCAL_STT", "1")
    import faster_whisper

    monkeypatch.setattr(
        faster_whisper,
        "WhisperModel",
        lambda *a, **kw: (_ for _ in ()).throw(OSError("model not cached locally")),
    )

    resolver = lv.LiveSTTResolver(engine)
    transcript = resolver.transcribe(_tone_pcm16(100))
    assert transcript == "check nodaysidle"


def test_live_voice_enabled_and_port_and_tailscale_rebind(monkeypatch) -> None:
    monkeypatch.setattr(lv, "get_remote_token", lambda: STRONG_TOKEN)
    monkeypatch.delenv("KUREK_LIVE_VOICE", raising=False)
    monkeypatch.delenv("KUREK_LIVE_PORT", raising=False)
    assert lv.live_voice_enabled() is True
    assert lv.resolve_live_port(8790) == 8791

    monkeypatch.setenv("KUREK_LIVE_PORT", "18799")
    assert lv.resolve_live_port(8790) == 18799

    monkeypatch.setenv("KUREK_LIVE_VOICE", "off")
    assert lv.live_voice_enabled() is False

    monkeypatch.setenv("KUREK_LIVE_VOICE", "1")
    monkeypatch.setattr(lv, "get_remote_token", lambda: "short")
    assert lv.live_voice_enabled() is False

    # Tailscale rebind also binds LiveVoiceManager
    monkeypatch.setattr(daemon, "require_strong_remote_token_for_bind", lambda: STRONG_TOKEN)
    monkeypatch.setattr(daemon, "detect_tailscale_ipv4", lambda: "100.64.9.9")
    http_bound: list[tuple[str, int]] = []
    live_bound: list[str] = []
    monkeypatch.setattr(daemon, "_start_http_server", lambda h, p: http_bound.append((h, p)))

    class _Ticks:
        def __init__(self, n: int) -> None:
            self.left = n

        def wait(self, _t: float) -> bool:
            self.left -= 1
            return self.left < 0

    fake_live = SimpleNamespace(port=18794, bind_host=lambda h: live_bound.append(h))
    bound = {"127.0.0.1"}
    daemon._tailscale_rebind_loop(18793, bound, _Ticks(2), live_manager=fake_live)
    assert http_bound == [("100.64.9.9", 18793)]
    assert live_bound == ["100.64.9.9"]


# ---------------------------------------------------------------------------
# 5. Live WebSocket server integration tests (auth, roundtrip, tools, barge-in)
# ---------------------------------------------------------------------------

def _start_live_server(engine, monkeypatch, *, token: str = STRONG_TOKEN, pace: bool = False):
    monkeypatch.setattr(lv, "get_remote_token", lambda: token)
    mgr = lv.LiveVoiceManager(engine, port=0, pace_audio=pace)
    mgr.bind_host("127.0.0.1")
    port = mgr.actual_port("127.0.0.1")
    assert port is not None
    return mgr, port


def test_ws_auth_and_origin_csrf_rejection(monkeypatch) -> None:
    engine = _make_lite_engine(monkeypatch)
    mgr, port = _start_live_server(engine, monkeypatch)
    try:
        # Missing Authorization -> 401
        with pytest.raises(InvalidStatus) as exc:
            connect(f"ws://127.0.0.1:{port}/live")
        assert exc.value.response.status_code == 401

        # Wrong Bearer token -> 401
        with pytest.raises(InvalidStatus) as exc:
            connect(
                f"ws://127.0.0.1:{port}/live",
                additional_headers={"Authorization": "Bearer " + "x" * 40},
            )
        assert exc.value.response.status_code == 401

        # Origin header present (even with valid token) -> 403 CSRF defense
        with pytest.raises(InvalidStatus) as exc:
            connect(
                f"ws://127.0.0.1:{port}/live",
                additional_headers={
                    "Authorization": f"Bearer {STRONG_TOKEN}",
                    "Origin": "https://evil.example",
                },
            )
        assert exc.value.response.status_code == 403

        # Wrong path -> 404
        with pytest.raises(InvalidStatus) as exc:
            connect(
                f"ws://127.0.0.1:{port}/other",
                additional_headers={"Authorization": f"Bearer {STRONG_TOKEN}"},
            )
        assert exc.value.response.status_code == 404
    finally:
        mgr.shutdown()


def test_ws_full_roundtrip_pcm_tool_and_exec_gate(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("KUREK_REMOTE_ALLOW_EXEC", raising=False)
    monkeypatch.setenv("KUREK_LIVE_SILENCE_MS", "200")
    vocab_file = tmp_path / "dictionary.json"
    vocab_file.write_text(
        json.dumps({"replacements": [{"original": "no days idle", "with": "nodaysidle"}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("KUREK_VOCAB_FILE", str(vocab_file))

    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    engine.stt = SimpleNamespace(transcribe=lambda audio, sample_rate=16000: "check no days idle")
    engine.tts._engine = SimpleNamespace(voice_id="altair")
    wav_reply = _wav_bytes(120, rate=24000, channels=1, amp=0.25)
    engine.synthesize_speech_bytes = lambda text: wav_reply

    tool_calls_ran: list[tuple[str, dict]] = []
    engine.actions = SimpleNamespace(
        run=lambda name, args: (tool_calls_ran.append((name, args)), "All clean")[1]
    )

    turn_num = {"n": 0}

    def fake_stream(**_kw):
        turn_num["n"] += 1
        if turn_num["n"] == 1:
            # Attempt one blocked exec tool + one allowed read tool
            yield {
                "type": "tool_calls",
                "content": "",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "desktop_control",
                            "arguments": '{"action": "clean"}',
                        },
                    },
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {
                            "name": "weather_report",
                            "arguments": '{"city": "Ljubljana"}',
                        },
                    },
                ],
            }
            return
        yield {"type": "sentence", "sentence": "Nodaysidle is online."}
        yield {"type": "done", "full_content": "Nodaysidle is online."}

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)

    mgr, port = _start_live_server(engine, monkeypatch, pace=False)
    try:
        with connect(
            f"ws://127.0.0.1:{port}/live",
            additional_headers={"Authorization": f"Bearer {STRONG_TOKEN}"},
        ) as ws:
            first = json.loads(ws.recv(timeout=3.0))
            assert first == {
                "type": "session.updated",
                "in_rate": 16000,
                "out_rate": 24000,
                "voice": "altair",
            }
            second = json.loads(ws.recv(timeout=3.0))
            assert second == {"type": "kurek.state", "state": "listening"}

            # Stream quiet pre-roll, 360 ms speech, 260 ms silence
            for frame in _frames_20ms(_silence_pcm16(200)):
                ws.send(frame)
            for frame in _frames_20ms(_tone_pcm16(360, amp=0.25)):
                ws.send(frame)
            for frame in _frames_20ms(_silence_pcm16(260)):
                ws.send(frame)

            json_events: list[dict] = []
            pcm_chunks: list[bytes] = []
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                msg = ws.recv(timeout=2.0)
                if isinstance(msg, bytes):
                    pcm_chunks.append(msg)
                else:
                    ev = json.loads(msg)
                    json_events.append(ev)
                    if (
                        ev == {"type": "kurek.state", "state": "listening"}
                        and any(e.get("type") == "response.output_audio_transcript.done" for e in json_events)
                    ):
                        break

            # Verify full event sequence & PCM output
            assert {"type": "kurek.state", "state": "thinking"} in json_events
            assert {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "check nodaysidle",
            } in json_events
            tool_evs = [e for e in json_events if e.get("type") == "kurek.tool"]
            assert any(e["name"] == "weather_report" and e["arguments"] == {"city": "Ljubljana"} for e in tool_evs)
            assert {"type": "kurek.state", "state": "speaking"} in json_events
            assert {
                "type": "response.output_audio_transcript.done",
                "transcript": "Nodaysidle is online.",
            } in json_events
            assert json_events[-1] == {"type": "kurek.state", "state": "listening"}

            # Blocked exec tool was NOT executed by actions.run!
            assert tool_calls_ran == [("weather_report", {"city": "Ljubljana"})]

            # Received 24 kHz PCM16 frames (40 ms = 1920 bytes)
            total_pcm = b"".join(pcm_chunks)
            assert len(total_pcm) == 24000 * 2 * 120 // 1000
            assert pcm_chunks[0] and len(pcm_chunks[0]) == lv.OUT_FRAME_BYTES
    finally:
        mgr.shutdown()


def test_ws_barge_in_manual_and_end_turn(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("KUREK_LIVE_SILENCE_MS", "2000")
    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    engine.stt = SimpleNamespace(transcribe=lambda audio, sample_rate=16000: "long explanation")
    # 1.5 seconds of audio so speaking stays active long enough for barge-in
    long_wav = _wav_bytes(1500, rate=24000, channels=1, amp=0.25)
    engine.synthesize_speech_bytes = lambda text: long_wav

    seen_cancel: list[threading.Event] = []
    orig_handle = engine.handle_text_query

    def wrapped_handle(*args, **kwargs):
        if kwargs.get("cancel_event") is not None:
            seen_cancel.append(kwargs["cancel_event"])
        return orig_handle(*args, **kwargs)

    engine.handle_text_query = wrapped_handle

    def fake_stream(**_kw):
        yield {"type": "sentence", "sentence": "One very long spoken reply."}
        yield {"type": "done", "full_content": "One very long spoken reply."}

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)

    # Enable pacing so speaking lasts ~1.5s and barge-in interrupts mid-stream!
    mgr, port = _start_live_server(engine, monkeypatch, pace=True)
    try:
        with connect(
            f"ws://127.0.0.1:{port}/live",
            additional_headers={"Authorization": f"Bearer {STRONG_TOKEN}"},
        ) as ws:
            ws.recv(timeout=2.0)  # session.updated
            ws.recv(timeout=2.0)  # listening

            # Send 300 ms speech then manual end_turn (without waiting 2000 ms!)
            for frame in _frames_20ms(_tone_pcm16(300, amp=0.25)):
                ws.send(frame)
            ws.send(json.dumps({"type": "end_turn"}))

            # Wait until speaking starts and at least 1 PCM chunk arrives
            got_speaking = False
            got_pcm = 0
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not (got_speaking and got_pcm >= 1):
                msg = ws.recv(timeout=2.0)
                if isinstance(msg, bytes):
                    got_pcm += 1
                else:
                    ev = json.loads(msg)
                    if ev == {"type": "kurek.state", "state": "speaking"}:
                        got_speaking = True

            assert got_speaking and got_pcm >= 1

            # Trigger immediate manual barge-in
            ws.send(json.dumps({"type": "barge_in"}))

            saw_speech_started = False
            saw_listening = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not (saw_speech_started and saw_listening):
                msg = ws.recv(timeout=2.0)
                if isinstance(msg, str):
                    ev = json.loads(msg)
                    if ev.get("type") == "input_audio_buffer.speech_started":
                        saw_speech_started = True
                    elif ev == {"type": "kurek.state", "state": "listening"}:
                        saw_listening = True

            assert saw_speech_started
            assert saw_listening
            assert seen_cancel and seen_cancel[-1].is_set()
    finally:
        mgr.shutdown()


def test_ws_speaking_voice_barge_in_ignores_echo_and_accepts_loud_speech(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("KUREK_LIVE_SILENCE_MS", "2000")
    engine = _make_lite_engine(monkeypatch)
    engine.history_file = tmp_path / "hist.json"
    engine.stt = SimpleNamespace(transcribe=lambda audio, sample_rate=16000: "keep talking")
    long_wav = _wav_bytes(1800, rate=24000, channels=1, amp=0.25)
    engine.synthesize_speech_bytes = lambda text: long_wav

    seen_cancel: list[threading.Event] = []
    orig_handle = engine.handle_text_query

    def wrapped_handle(*args, **kwargs):
        if kwargs.get("cancel_event") is not None:
            seen_cancel.append(kwargs["cancel_event"])
        return orig_handle(*args, **kwargs)

    engine.handle_text_query = wrapped_handle
    monkeypatch.setattr(
        daemon,
        "stream_deepseek_sentences",
        lambda **_kw: iter([
            {"type": "sentence", "sentence": "Long speaking output for echo test."},
            {"type": "done", "full_content": "Long speaking output for echo test."},
        ]),
    )

    mgr, port = _start_live_server(engine, monkeypatch, pace=True)
    try:
        with connect(
            f"ws://127.0.0.1:{port}/live",
            additional_headers={"Authorization": f"Bearer {STRONG_TOKEN}"},
        ) as ws:
            ws.recv(timeout=2.0)  # session.updated
            ws.recv(timeout=2.0)  # listening

            # Calibrate quiet room floor, then trigger a turn via end_turn
            for frame in _frames_20ms(_tone_pcm16(240, freq_hz=250.0, amp=0.003)):
                ws.send(frame)
            for frame in _frames_20ms(_tone_pcm16(300, amp=0.25)):
                ws.send(frame)
            ws.send(json.dumps({"type": "end_turn"}))

            # Wait until server enters speaking state
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                msg = ws.recv(timeout=2.0)
                if isinstance(msg, str) and json.loads(msg) == {"type": "kurek.state", "state": "speaking"}:
                    break
            else:
                pytest.fail("server never entered speaking state")

            # Send 400 ms of moderate loudspeaker echo (amp 0.03): must NOT trigger barge-in
            for frame in _frames_20ms(_tone_pcm16(400, freq_hz=400.0, amp=0.03)):
                ws.send(frame)
            time.sleep(0.05)
            assert seen_cancel and not seen_cancel[-1].is_set()

            # Send 300 ms (>= 220 ms) of loud direct speech (amp 0.30): MUST trigger barge-in!
            for frame in _frames_20ms(_tone_pcm16(300, freq_hz=440.0, amp=0.30)):
                ws.send(frame)

            saw_speech_started = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not saw_speech_started:
                msg = ws.recv(timeout=2.0)
                if isinstance(msg, str) and json.loads(msg).get("type") == "input_audio_buffer.speech_started":
                    saw_speech_started = True

            assert saw_speech_started
            assert seen_cancel[-1].is_set()
    finally:
        mgr.shutdown()
