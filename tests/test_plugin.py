"""Tests for windows-toast hook logic, with the toast sender stubbed out."""

import importlib.util
import json
import pathlib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("windows_toast", ROOT / "__init__.py")
wt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wt)
_REAL_SEND_TOAST = wt._send_toast  # captured before the autouse fixture stubs it out


class _Ctx:
    def __init__(self, settings=None):
        self.settings = settings or {}
        self.hooks = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, fn):
        self.hooks[name] = fn


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    for d in (wt._turn_start, wt._last_summary, wt._subagent_sessions, wt._last_done):
        d.clear()
    clock = [1000.0]
    monkeypatch.setattr(wt.time, "monotonic", lambda: clock[0])
    sent = []
    monkeypatch.setattr(wt, "_send_toast", lambda title, body: sent.append((title, body)))
    yield clock, sent
    for d in (wt._turn_start, wt._last_summary, wt._subagent_sessions, wt._last_done):
        d.clear()


def _plugin(**settings):
    ctx = _Ctx(settings)
    wt.register(ctx)
    return ctx.hooks


def test_long_turn_notifies_with_clipped_summary(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 42
    reply = "Done. " + "word " * 60
    hooks["post_llm_call"](session_id="s1", assistant_response=reply)
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")

    assert len(sent) == 1
    title, body = sent[0]
    assert title == "Hermes: task complete"
    assert body.startswith("Finished in 42s — Done.")
    summary = body.split(" — ", 1)[1]
    assert len(summary) == 80 and summary.endswith("…")


def test_short_turn_is_silent(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 29.9
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    assert sent == []


def test_threshold_and_summary_chars_are_configurable(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin(completion_min_seconds=5, summary_chars=20, show_summary=True)
    hooks["pre_llm_call"](session_id="s1", platform="cli")
    clock[0] += 7
    hooks["post_llm_call"](session_id="s1", assistant_response="a fairly long reply that will be cut")
    hooks["on_session_end"](session_id="s1", completed=True, platform="cli")
    assert len(sent) == 1
    assert sent[0][1].endswith("…") and len(sent[0][1].split(" — ", 1)[1]) == 20


def test_show_summary_off(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin(show_summary=False)
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 60
    hooks["post_llm_call"](session_id="s1", assistant_response="hidden")
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    assert sent == [("Hermes: task complete", "Finished in 1m 00s")]


def test_subagent_child_never_notifies(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["subagent_start"](child_session_id="child")
    hooks["pre_llm_call"](session_id="child", platform="tui")
    clock[0] += 120
    hooks["on_session_end"](session_id="child", completed=True, platform="tui")
    assert sent == []


def test_interrupted_turn_is_silent_but_failed_turn_notifies(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 60
    hooks["on_session_end"](session_id="s1", completed=False, interrupted=True, platform="tui")
    assert sent == []

    hooks["pre_llm_call"](session_id="s2", platform="tui")
    clock[0] += 60
    hooks["on_session_end"](session_id="s2", completed=False, failed=True,
                            turn_exit_reason="timeout", platform="tui")
    assert len(sent) == 1
    assert sent[0][0] == "Hermes: task stopped"
    assert "timeout" in sent[0][1]


def test_failures_notify_can_be_disabled(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin(notify_failures=False)
    hooks["pre_llm_call"](session_id="s2", platform="tui")
    clock[0] += 60
    hooks["on_session_end"](session_id="s2", completed=False, failed=True, platform="tui")
    assert sent == []


def test_cron_is_skipped_and_duplicate_end_is_deduped(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["pre_llm_call"](session_id="c1", platform="cron")
    clock[0] += 60
    hooks["on_session_end"](session_id="c1", completed=True, platform="cron")
    assert sent == []

    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 60
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    assert len(sent) == 1
    # A second end without a new pre_llm_call (e.g. CLI exit handler) has no start time left.
    clock[0] += 60
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    assert len(sent) == 1


def test_clip_collapses_whitespace_and_truncates():
    assert wt._clip("  a\n b  ", 10) == "a b"
    assert wt._clip("abcdef", 4) == "abc…"
    assert wt._took(42) == "42s"
    assert wt._took(125) == "2m 05s"


class _InlineThread:
    """Thread stand-in that runs the target immediately (deterministic tests)."""

    def __init__(self, target=None, **_):
        self._target = target

    def start(self):
        self._target()


def test_toast_text_goes_over_stdin_and_no_environment_is_passed(monkeypatch):
    """WSL does not forward Hermes env vars to Windows (no WSLENV), so the text must go on stdin."""
    calls = []

    class _Done:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return _Done()

    monkeypatch.setattr(wt, "_powershell", lambda: "powershell.exe")
    monkeypatch.setattr(wt.subprocess, "run", fake_run)
    monkeypatch.setattr(wt.threading, "Thread", _InlineThread)

    _REAL_SEND_TOAST("Hermes: task complete", "Finished in 42s — 中文摘要")

    assert len(calls) == 1
    cmd, kw = calls[0]
    assert "-EncodedCommand" in cmd
    assert kw["env"] == {}  # nothing from Hermes's environment (provider keys included) is passed
    payload = json.loads(kw["input"].decode("utf-8"))
    assert payload == {"title": "Hermes: task complete", "body": "Finished in 42s — 中文摘要"}
    assert "OpenStandardInput" in wt._PS_SCRIPT and "ConvertFrom-Json" in wt._PS_SCRIPT
    assert "$env:HERMES_TOAST" not in wt._PS_SCRIPT


def test_missing_powershell_is_silent(monkeypatch):
    calls = []
    monkeypatch.setattr(wt, "_powershell", lambda: None)
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(wt.threading, "Thread", _InlineThread)
    _REAL_SEND_TOAST("Hermes: task complete", "Finished in 42s")
    assert calls == []
