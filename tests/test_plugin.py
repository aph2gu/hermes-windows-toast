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
_REAL_DISPLAY_LANGUAGE = wt._hermes_display_language  # same for the language seam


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
    # Deterministic wording: no Hermes display language, no locale env -> English unless a test sets one.
    monkeypatch.setattr(wt, "_host_language_reader", None)
    monkeypatch.setattr(wt, "_hermes_display_language", lambda: None)
    for var in ("HERMES_LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(var, raising=False)
    clock = [1000.0]
    monkeypatch.setattr(wt.time, "monotonic", lambda: clock[0])
    sent = []
    monkeypatch.setattr(wt, "_send_toast", lambda title, lines: sent.append((title, lines)))
    yield clock, sent
    for d in (wt._turn_start, wt._last_summary, wt._subagent_sessions, wt._last_done):
        d.clear()


def _plugin(**settings):
    ctx = _Ctx(settings)
    wt.register(ctx)
    return ctx.hooks


def test_long_turn_notifies_with_two_line_summary(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin()
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 42
    reply = "**Done.** " + "word " * 60
    hooks["post_llm_call"](session_id="s1", assistant_response=reply)
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")

    assert len(sent) == 1
    title, lines = sent[0]
    assert title == "Hermes: task complete · 42s"
    assert len(lines) == 2
    assert lines[0].startswith("Done.")
    assert "**" not in " ".join(lines)
    assert lines[-1].endswith("…")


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
    title, lines = sent[0]
    assert title == "Hermes: task complete · 7s"
    assert len(lines) == 1
    assert lines[0].endswith("…") and len(lines[0]) == 20


def test_show_summary_off(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin(show_summary=False)
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 60
    hooks["post_llm_call"](session_id="s1", assistant_response="hidden")
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    assert sent == [("Hermes: task complete · 1m 00s", [])]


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
    title, lines = sent[0]
    assert title == "Hermes: task stopped · 1m 00s"
    assert lines[0] == "Ended without finishing (timeout)"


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


def test_markdown_is_stripped_from_summary():
    raw = ("## 结果\n- **完成**了 `代码` 与 [链接](https://example.com/path)\n"
           "```python\nprint('x')\n```\n> 引用 *斜体* ~~删除~~\n| a | b |\n|---|---|\n")
    lines = wt._summary_lines(raw, 300, 300)
    text = " ".join(lines)
    for token in ("**", "`", "##", "](", "~~", "|", "> "):
        assert token not in text
    assert "结果" in text and "完成" in text and "代码" in text and "链接" in text
    assert "https://" not in text


def test_two_line_wrapping_by_display_width():
    assert wt._wrap_lines("abcdefghij", 4, 2) == ["abcd", "efg…"]
    assert wt._wrap_lines("中文测试一二三四五六", 8, 2) == ["中文测试", "一二三…"]
    assert wt._wrap_lines("short", 40, 2) == ["short"]
    assert wt._wrap_lines("", 40, 2) == []


def test_language_normalization():
    assert wt._normalize_language("zh") == "zh"
    assert wt._normalize_language("zh_CN.UTF-8") == "zh"
    assert wt._normalize_language("ZH-hans") == "zh"
    assert wt._normalize_language("chinese") == "zh"
    assert wt._normalize_language("en_US.UTF-8") == "en"
    assert wt._normalize_language("zh-Hant") == "en"  # Traditional is not covered yet
    assert wt._normalize_language("") == "en"


def test_language_resolution_order(monkeypatch):
    assert wt._resolve_language("auto") == "en"  # no Hermes language, no locale env
    monkeypatch.setenv("LANG", "zh_CN.UTF-8")
    assert wt._resolve_language("auto") == "zh"
    monkeypatch.setenv("HERMES_LANGUAGE", "en")
    assert wt._resolve_language("auto") == "en"
    monkeypatch.setattr(wt, "_hermes_display_language", lambda: "zh")
    assert wt._resolve_language("auto") == "zh"  # Hermes display language outranks process locale
    assert wt._resolve_language("en") == "en"    # explicit setting wins


def test_register_reads_display_language_via_plugin_policy(monkeypatch):
    class _Policy:
        def host_setting(self, key):
            assert key == "display.language"
            return "zh"

    ctx = _Ctx({})
    ctx.policy = _Policy()
    wt.register(ctx)
    monkeypatch.setattr(wt, "_hermes_display_language", _REAL_DISPLAY_LANGUAGE)
    assert wt._resolve_language("auto") == "zh"
    assert wt._resolve_language("en") == "en"


def test_chinese_wording_when_language_is_zh(_clean_state):
    clock, sent = _clean_state
    hooks = _plugin(language="zh")
    hooks["pre_llm_call"](session_id="s1", platform="tui")
    clock[0] += 42
    hooks["post_llm_call"](session_id="s1", assistant_response="完成")
    hooks["on_session_end"](session_id="s1", completed=True, platform="tui")
    title, lines = sent[0]
    assert title == "Hermes: 任务完成 · 42s"
    assert lines == ["完成"]

    hooks["pre_llm_call"](session_id="s2", platform="tui")
    clock[0] += 60
    hooks["on_session_end"](session_id="s2", completed=False, failed=True,
                            turn_exit_reason="timeout", platform="tui")
    title, lines = sent[1]
    assert title == "Hermes: 任务中止 · 1m 00s"
    assert lines == ["未完成就结束了（timeout）"]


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

    _REAL_SEND_TOAST("Hermes: task complete · 42s", ["Finished in 42s", "中文摘要"])

    assert len(calls) == 1
    cmd, kw = calls[0]
    assert "-EncodedCommand" in cmd
    assert kw["env"] == {}  # nothing from Hermes's environment (provider keys included) is passed
    payload = json.loads(kw["input"].decode("utf-8"))
    assert payload == {"title": "Hermes: task complete · 42s",
                       "lines": ["Finished in 42s", "中文摘要"]}
    assert "OpenStandardInput" in wt._PS_SCRIPT and "ConvertFrom-Json" in wt._PS_SCRIPT
    assert 'template="ToastGeneric"' in wt._PS_SCRIPT
    assert "$env:HERMES_TOAST" not in wt._PS_SCRIPT


def test_missing_powershell_is_silent(monkeypatch):
    calls = []
    monkeypatch.setattr(wt, "_powershell", lambda: None)
    monkeypatch.setattr(wt.subprocess, "run", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(wt.threading, "Thread", _InlineThread)
    _REAL_SEND_TOAST("Hermes: task complete · 42s", "Finished in 42s")
    assert calls == []
