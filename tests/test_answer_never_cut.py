"""Owner, 2026-12-08: Kurek's answer is never cut."""
import kurek_daemon as daemon
from tests.test_daemon_pipeline import _tool_call_event
from tests.test_summary_round import _script
from tests.test_turn_endings import _engine


def _silent_after_tool(monkeypatch, tmp_path, tool_output: str):
    engine = _engine(monkeypatch, tmp_path, run=lambda _name, _args: tool_output)
    _script(
        monkeypatch,
        [_tool_call_event("file_controller", '{"action": "read", "path": "a.md"}')],
        [{"type": "done", "full_content": ""}],
        [{"type": "done", "full_content": ""}],  # the summary round says nothing too
    )
    return engine, engine.handle_text_query("read a.md", mute_speaker=True)


def test_a_long_tool_error_is_given_whole(monkeypatch, tmp_path):
    err = "error: " + "x" * 600 + " END"
    _, reply = _silent_after_tool(monkeypatch, tmp_path, err)
    assert reply.endswith("END"), reply


def test_long_tool_output_is_not_replaced_by_done(monkeypatch, tmp_path):
    out = "line one\nline two\n" + "y" * 300 + " LAST"
    _, reply = _silent_after_tool(monkeypatch, tmp_path, out)
    assert reply != "Done." and "LAST" in reply, reply


def _stream_rounds(monkeypatch, rounds):
    calls = []

    def fake_stream(**kw):
        calls.append(kw)
        yield from rounds[min(len(calls), len(rounds)) - 1]

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)
    return calls


def _said(text, truncated=None):
    done = {"type": "done", "full_content": text}
    if truncated:
        done["truncated"] = truncated
    return [{"type": "sentence", "sentence": text, "full_content": text}, done]


def test_an_answer_cut_by_length_is_continued(monkeypatch, tmp_path):
    engine = _engine(monkeypatch, tmp_path)
    calls = _stream_rounds(monkeypatch, [_said("Part one.", "length"), _said("Part two.")])
    reply = engine.handle_text_query("tell me everything")
    assert len(calls) == 2
    assert calls[1]["tool_choice"] == "none"
    assert calls[1]["messages"][-2] == {"role": "assistant", "content": "Part one."}
    assert calls[1]["messages"][-1] == {"role": "user", "content": daemon.CONTINUE_PROMPT}
    assert engine.tts.spoken == ["Part one.", "Part two."]
    assert reply == "Part one. Part two."
    assert not any(n in reply for n in daemon.TRUNCATED_NOTICES.values())
    assert engine.history[-1]["content"] == "Part one. Part two."


def test_a_dropped_connection_is_continued(monkeypatch, tmp_path):
    engine = _engine(monkeypatch, tmp_path)
    _stream_rounds(monkeypatch, [_said("Part one.", "connection"), _said("Part two.")])
    assert engine.handle_text_query("tell me everything") == "Part one. Part two."


def test_continuing_gives_up_and_says_so(monkeypatch, tmp_path):
    engine = _engine(monkeypatch, tmp_path)
    calls = _stream_rounds(monkeypatch, [_said("More.", "length")])
    reply = engine.handle_text_query("tell me everything")
    assert len(calls) == 1 + daemon.MAX_CONTINUATIONS
    assert reply.endswith(daemon.TRUNCATED_NOTICES["length"])


def test_cancel_stops_continuing(monkeypatch, tmp_path):
    engine = _engine(monkeypatch, tmp_path)
    calls = []

    def fake_stream(**kw):
        calls.append(kw)
        engine._cancel_requested = True  # the owner cancels while part one plays
        yield from _said("Part one.", "length")

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)
    engine.handle_text_query("tell me everything")
    assert len(calls) == 1


def test_cancel_during_a_continuation_stops_the_next_one(monkeypatch, tmp_path):
    engine = _engine(monkeypatch, tmp_path)
    calls = []

    def fake_stream(**kw):
        calls.append(kw)
        if len(calls) == 2:
            engine._cancel_requested = True  # the owner cancels while the continuation plays
        yield from _said("More.", "length")

    monkeypatch.setattr(daemon, "stream_deepseek_sentences", fake_stream)
    engine.handle_text_query("tell me everything")
    assert len(calls) == 2
