"""Each TTS API key goes only to its own provider."""
from __future__ import annotations

import os

os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

from types import SimpleNamespace  # noqa: E402

import core.tts as tts_mod  # noqa: E402
from tests.test_stream_errors import _make_lite_engine  # noqa: E402


def test_daemon_passes_only_the_xai_key_to_the_tts_player(monkeypatch) -> None:
    import kurek_daemon as daemon

    first = _make_lite_engine(monkeypatch)  # patches the hardware side; its fake TTS is reused below
    monkeypatch.setattr(daemon, "get_xai_key", lambda: None)
    monkeypatch.setattr(daemon, "get_openrouter_api_key", lambda: "or-test")
    monkeypatch.setattr(daemon, "get_gemini_key", lambda: "gem-test")
    captured: list[dict] = []
    monkeypatch.setattr(daemon, "create_tts_player", lambda cfg: captured.append(cfg) or first.tts)

    daemon.KurekEngine()

    assert captured, "the engine never built a TTS player"
    assert captured[-1]["tts_engine"] == "xai"  # cloud voice is still used
    assert captured[-1].get("xai_api_key") in ("", None)  # no foreign key posing as the xAI key


def test_engine_without_xai_key_never_calls_x_ai(monkeypatch) -> None:
    monkeypatch.setattr("memory.config_manager.get_xai_key", lambda: None)
    monkeypatch.setattr("memory.config_manager.get_openrouter_api_key", lambda: "or-test")
    monkeypatch.setattr("memory.config_manager.get_gemini_key", lambda: "gem-test")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    engine = tts_mod.XAITTSEngine(api_key="")
    urls: list[str] = []

    def fake_post(url, **_kw):
        urls.append(url)
        return SimpleNamespace(status_code=200, content=b"ID3", text="")

    monkeypatch.setattr(engine._http, "post", fake_post)
    assert engine.synthesize("Hi.") == b"ID3"
    assert urls, "no request was made"
    assert not any("x.ai/" in u for u in urls)
    assert "openrouter.ai" in urls[0]
