"""Owner, 2026-12-08: Kurek holds no x.ai account. The Grok voice comes through OpenRouter only,
then Gemini. Nothing reads an x.ai key and nothing is sent to x.ai."""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import base64  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402

import core.tts as tts_mod  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setattr("memory.config_manager.get_openrouter_api_key", lambda: "or-test")
    monkeypatch.setattr("memory.config_manager.get_gemini_key", lambda: "gem-test")
    monkeypatch.delenv("KUREK_TTS_VOICE", raising=False)
    monkeypatch.delenv("KUREK_TTS_MODEL", raising=False)


def test_an_xai_key_in_the_environment_is_never_used(monkeypatch, keys) -> None:
    monkeypatch.setenv("XAI_API_KEY", "xai-" + "fake" * 8)
    engine = tts_mod.CloudTTSEngine()
    seen: list[tuple[str, dict]] = []

    def fake_post(url, **kw):
        seen.append((url, kw))
        return SimpleNamespace(status_code=200, content=b"ID3", text="")

    monkeypatch.setattr(engine._http, "post", fake_post)
    assert engine.synthesize("Hello there.") == b"ID3"
    assert [u for u, _ in seen] == ["https://openrouter.ai/api/v1/audio/speech"]
    assert not any("x.ai" in u for u, _ in seen)
    assert "xai-" not in repr(seen)  # the fake x.ai key is not in any header or body
    assert not hasattr(engine, "api_key")


def test_openrouter_is_asked_for_the_grok_voice_model_and_gemini_follows_a_failure(monkeypatch, keys) -> None:
    engine = tts_mod.CloudTTSEngine()
    urls: list[str] = []
    bodies: list[dict] = []
    wav = base64.b64encode(b"RIFFwav").decode()

    def fake_post(url, **kw):
        urls.append(url)
        bodies.append(kw["json"])
        if "openrouter" in url:
            return SimpleNamespace(status_code=500, content=b"", text="down")
        reply = {"candidates": [{"content": {"parts": [{"inlineData": {"data": wav}}]}}]}
        return SimpleNamespace(status_code=200, json=lambda: reply)

    monkeypatch.setattr(engine._http, "post", fake_post)
    assert engine.synthesize("Hello there.") == b"RIFFwav"
    assert "openrouter.ai" in urls[0] and "generativelanguage.googleapis.com" in urls[1]
    assert len(urls) == 2
    assert bodies[0] == {"model": "x-ai/grok-voice-tts-1.0", "input": "Hello there.",
                         "voice": "altair", "response_format": "mp3"}


def test_the_default_voice_is_altair(keys) -> None:
    assert tts_mod.CloudTTSEngine().voice_id == "altair"


def test_the_voice_env_wins_and_is_lowercased(monkeypatch, keys) -> None:
    monkeypatch.setenv("KUREK_TTS_VOICE", "Leo")
    assert tts_mod.CloudTTSEngine().voice_id == "leo"


def test_the_old_name_sol_still_maps_to_sal(monkeypatch, keys) -> None:
    monkeypatch.setenv("KUREK_TTS_VOICE", "sol")
    assert tts_mod.CloudTTSEngine().voice_id == "sal"


def test_the_player_factory_builds_the_cloud_engine_by_default(keys) -> None:
    for config in ({}, {"tts_engine": "cloud", "tts_voice": "altair"}):
        player = tts_mod.create_tts_player(config)
        assert isinstance(player._engine, tts_mod.CloudTTSEngine)
        assert player._engine.voice_id == "altair"
    assert isinstance(tts_mod.create_tts_player({"tts_engine": "system"})._engine, tts_mod.SystemSpeechEngine)


def test_the_daemon_imports_with_native_live_voice_and_no_xai() -> None:
    import kurek_daemon  # noqa: F401

    live_path = ROOT / "core" / "live_voice.py"
    assert live_path.exists()
    for path in (live_path, ROOT / "kurek_daemon.py", ROOT / "core" / "tts.py"):
        src = path.read_text(encoding="utf-8")
        assert "api.x.ai" not in src
        assert "XAI_API_KEY" not in src
        assert "get_xai_key" not in src


def test_no_x_ai_key_reader_is_left() -> None:
    from memory import config_manager

    assert not hasattr(config_manager, "get_xai_key")
