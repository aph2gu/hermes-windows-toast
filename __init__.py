"""windows-toast: native Windows toast notifications for long Hermes turns, from inside WSL.

Derived from linux-notify (https://github.com/codepilots/hermes-linux-notify, MIT,
Copyright (c) 2026 Autumn Thomson): the hook timing/gating structure, ``_clip`` and the config
helpers are adapted from it; the transport is Windows toasts instead of notify-send.

Hooks:
  pre_llm_call    -> records when a turn started (timing only)
  post_llm_call   -> keeps the turn's final reply for the summary
  subagent_start  -> remembers child sessions so subagents never notify
  on_session_end  -> "Hermes: task complete" / "Hermes: task stopped" for turns that ran
                     at least completion_min_seconds (default 30s)

The toast is shown by Windows PowerShell (powershell.exe, reached through WSL interop) via the
WinRT ToastNotificationManager. The title and body lines are sent to PowerShell on stdin as a
UTF-8 JSON object; the child process gets an empty environment (WSL would not forward Hermes
variables to Windows unless they were named in WSLENV, and this way no provider keys can reach
it either). Windows only displays toasts for an AppUserModelID that has a Start Menu shortcut,
so the first toast creates "%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Hermes Toast.lnk"
carrying AppUserModelID ``hermes.windows-toast``. Every PowerShell call runs on a short-lived
daemon thread, so hooks never block the agent. Nothing leaves the machine: no network, no
telemetry, only a local toast.

The final reply is markdown; toast text is plain, so the summary is flattened (headings, bold,
code fences, links, quotes, list markers stripped) and wrapped into up to two lines that fit the
toast width (``summary_chars`` and ``line_width`` settings). Toast wording follows Hermes' display
language (``display.language``, then ``HERMES_LANGUAGE``); Simplified Chinese strings are built in
and the ``language`` setting can force ``en`` or ``zh``. Other languages fall back to English.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata

logger = logging.getLogger(__name__)

APP_ID = "hermes.windows-toast"
_PS_FALLBACKS = (
    "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
)

_lock = threading.Lock()
_turn_start: dict[str, float] = {}        # session_id -> monotonic start
_last_summary: dict[str, str] = {}        # session_id -> last assistant reply
_subagent_sessions: set[str] = set()      # child session ids (never notify)
_last_done: dict[str, float] = {}         # session_id -> last notify time (dedupe)
_host_language_reader = None              # set by register(ctx); reads Hermes' display language

_LINE_WIDTH_DEFAULT = 40                  # display columns: CJK chars count 2, ASCII 1
_MAX_LINES = 2                            # toast body lines (title is the heading)

# Toast wording per language. The reply summary itself is shown in whatever language the model
# wrote it; only the fixed phrases are translated. Add a dict entry to add a language.
_STRINGS = {
    "en": {
        "complete": "Hermes: task complete",
        "stopped": "Hermes: task stopped",
        "ended": "Ended without finishing",
        "ended_reason": "Ended without finishing ({reason})",
    },
    "zh": {
        "complete": "Hermes: 任务完成",
        "stopped": "Hermes: 任务中止",
        "ended": "未完成就结束了",
        "ended_reason": "未完成就结束了（{reason}）",
    },
}
# Simplified Chinese aliases (Hermes' "zh" plus common tags); everything else resolves to English.
_ZH_SIMPLIFIED = frozenset({"zh", "zh-cn", "zh-hans", "zh-sg", "chinese", "mandarin"})

# One PowerShell script, compiled once per process and passed via -EncodedCommand. The title and
# body lines arrive on stdin as a UTF-8 JSON object {"title", "lines": [...]} (never interpolated
# into code, and never passed through the environment: WSL only forwards variables named in
# WSLENV), and are XML-escaped in PowerShell. The Start Menu shortcut is created only when
# missing: it carries the AppUserModelID that lets Windows show the toast under the name
# "Hermes Toast".
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$appId = 'hermes.windows-toast'
$lnk = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Hermes Toast.lnk'
if (-not (Test-Path -LiteralPath $lnk)) {
    $wsh = New-Object -ComObject WScript.Shell
    $sc = $wsh.CreateShortcut($lnk)
    $sc.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $sc.Arguments = '-NoProfile -WindowStyle Hidden -Command exit'
    $sc.Description = 'Hermes Toast notifications'
    $sc.Save()
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class HermesToastAumid {
    [StructLayout(LayoutKind.Sequential)]
    public struct PROPERTYKEY { public Guid fmtid; public uint pid; }
    [StructLayout(LayoutKind.Sequential, Pack = 1)]
    public struct PROPVARIANT { public ushort vt; public ushort r1; public ushort r2; public ushort r3; public IntPtr p; public IntPtr p2; }
    [ComImport, InterfaceType(ComInterfaceType.InterfaceIsIUnknown), Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99")]
    public interface IPropertyStore {
        void GetCount(out uint c);
        void GetAt(uint i, out PROPERTYKEY k);
        void GetValue(ref PROPERTYKEY k, out PROPVARIANT v);
        void SetValue(ref PROPERTYKEY k, ref PROPVARIANT v);
        void Commit();
    }
    [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
    static extern int SHGetPropertyStoreFromParsingName(string path, IntPtr pbc, uint flags, ref Guid riid, out IPropertyStore ppv);
    public static void Set(string path, string appId) {
        Guid iid = new Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99");
        IPropertyStore store;
        int hr = SHGetPropertyStoreFromParsingName(path, IntPtr.Zero, 2, ref iid, out store);
        if (hr != 0) throw new Exception("SHGetPropertyStoreFromParsingName hr=0x" + hr.ToString("X8"));
        PROPERTYKEY key = new PROPERTYKEY();
        key.fmtid = new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3");
        key.pid = 5;
        PROPVARIANT pv = new PROPVARIANT();
        pv.vt = 31;
        pv.p = Marshal.StringToCoTaskMemUni(appId);
        store.SetValue(ref key, ref pv);
        store.Commit();
        Marshal.FreeCoTaskMem(pv.p);
    }
}
"@
    [HermesToastAumid]::Set($lnk, $appId)
}
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), [System.Text.Encoding]::UTF8)
$payload = $reader.ReadToEnd() | ConvertFrom-Json
$texts = @([string]$payload.title)
foreach ($line in @($payload.lines)) {
    if ($null -ne $line) { $texts += [string]$line }
}
$sb = New-Object System.Text.StringBuilder
[void]$sb.Append('<toast><visual><binding template="ToastGeneric">')
$i = 1
foreach ($t in $texts) {
    $e = [System.Security.SecurityElement]::Escape($t)
    [void]$sb.Append('<text id="' + $i + '">' + $e + '</text>')
    $i++
}
[void]$sb.Append('</binding></visual></toast>')
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($sb.ToString())
$toast = New-Object Windows.UI.Notifications.ToastNotification $xml
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
"""

_ENCODED_SCRIPT = base64.b64encode(_PS_SCRIPT.encode("utf-16-le")).decode("ascii")


def _powershell() -> str | None:
    exe = shutil.which("powershell.exe")
    if exe:
        return exe
    for cand in _PS_FALLBACKS:
        if os.path.isfile(cand):
            return cand
    return None


def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: max(0, n - 1)].rstrip() + "…"


def _normalize_language(value) -> str:
    """Map a language tag ('zh', 'zh_CN.UTF-8', 'en-US', ...) to a built-in wording language."""
    key = str(value or "").strip().lower().replace("_", "-")
    for sep in (".", "@"):
        key = key.split(sep, 1)[0]
    return "zh" if key in _ZH_SIMPLIFIED else "en"


def _hermes_display_language() -> str | None:
    """Hermes' active display language (``HERMES_LANGUAGE`` > ``display.language``), read through the
    public host-settings seam wired by :func:`register`; None outside Hermes."""
    reader = _host_language_reader
    if reader is None:
        return None
    try:
        return reader()
    except Exception:
        return None


def _resolve_language(setting) -> str:
    """Wording language for the toast: explicit setting, or 'auto' -> Hermes display language ->
    process locale (HERMES_LANGUAGE, LC_ALL, LC_MESSAGES, LANG) -> English."""
    value = str(setting or "auto").strip().lower()
    if value and value not in ("auto", "default"):
        return _normalize_language(value)
    detected = _hermes_display_language()
    if detected:
        return _normalize_language(detected)
    for var in ("HERMES_LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        env = os.environ.get(var)
        if env:
            return _normalize_language(env)
    return "en"


def _strip_markdown(text) -> str:
    """Flatten a markdown reply into one plain line (toast text has no markdown renderer)."""
    s = str(text or "")
    s = re.sub(r"```[^\n]*", " ", s)                      # fenced-code delimiters
    s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)       # images -> alt text
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)        # links -> link text
    kept = []
    for raw in s.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.fullmatch(r"(\*\s*){3,}|(-\s*){3,}|(_\s*){3,}", line):
            continue                                      # horizontal rule
        if re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?", line):
            continue                                      # table separator row
        line = re.sub(r"^#{1,6}\s*", "", line)            # heading
        line = re.sub(r"^>\s*", "", line)                 # block quote
        line = re.sub(r"^[-*+]\s+", "", line)             # bullet list
        line = re.sub(r"^\d+[.)]\s+", "", line)           # numbered list
        kept.append(line)
    s = " ".join(kept)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s)                # **bold**
    s = re.sub(r"__(.+?)__", r"\1", s)                    # __bold__
    s = re.sub(r"~~(.+?)~~", r"\1", s)                    # ~~strike~~
    s = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", s)   # *italic*
    s = re.sub(r"(?<![\w_])_([^_\n]+)_(?![\w_])", r"\1", s)     # _italic_
    s = re.sub(r"`([^`]*)`", r"\1", s)                    # `inline code`
    s = re.sub(r"<[a-zA-Z/][^>]*>", " ", s)               # HTML tags
    s = s.replace("|", " ")                               # table pipes
    s = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|>~])", r"\1", s)  # backslash escapes
    return " ".join(s.split())


def _char_width(ch: str) -> int:
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _text_width(text: str) -> int:
    return sum(_char_width(ch) for ch in text)


def _wrap_lines(text: str, width: int, max_lines: int = _MAX_LINES) -> list[str]:
    """Wrap text by display width (CJK = 2 columns) into at most max_lines lines,
    appending an ellipsis to the last line when text does not fit."""
    width = max(4, int(width))
    lines: list[str] = []
    cur = ""
    used = 0
    overflow = False
    for ch in text:
        w = _char_width(ch)
        if cur and used + w > width:
            lines.append(cur.rstrip())
            cur, used = "", 0
            if len(lines) == max_lines:
                overflow = True
                break
        cur += ch
        used += w
    if not overflow and cur:
        lines.append(cur.rstrip())
    if overflow and lines:
        last = lines[-1]
        while last and _text_width(last) + 1 > width:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines[:max_lines]


def _summary_lines(text, max_chars: int, line_width: int) -> list[str]:
    """Turn a final reply into up to two plain toast lines."""
    plain = _strip_markdown(text)
    if not plain:
        return []
    if max_chars > 0 and len(plain) > max_chars:
        plain = plain[: max(0, max_chars - 1)].rstrip() + "…"
    return _wrap_lines(plain, line_width)


def _took(elapsed: float) -> str:
    secs = int(elapsed)
    mins, secs = divmod(secs, 60)
    return f"{mins}m {secs:02d}s" if mins else f"{secs}s"


def _send_toast(title: str, lines: str | list[str]) -> None:
    """Show one toast on a daemon thread; never raises into the agent.

    ``lines`` is up to two plain-text body lines (the title is the toast heading).
    """
    if isinstance(lines, str):
        lines = [lines]
    lines = [str(line) for line in (lines or []) if str(line).strip()][:_MAX_LINES]

    def run() -> None:
        exe = _powershell()
        if not exe:
            logger.debug("windows-toast: powershell.exe not found (not WSL/Windows); skipping toast")
            return
        try:
            payload = json.dumps({"title": title, "lines": lines}, ensure_ascii=False).encode("utf-8")
            out = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", _ENCODED_SCRIPT],
                # Empty environment on purpose: text goes over stdin, WSL would not forward WSL
                # variables to Windows without WSLENV anyway, and nothing from Hermes (provider
                # keys included) reaches the child. Windows supplies PowerShell's own variables
                # (APPDATA, SystemRoot, ...).
                env={}, input=payload, capture_output=True, timeout=25,
            )
            if out.returncode != 0:
                err = (out.stderr or b"").decode("utf-8", "replace").strip()
                logger.debug("windows-toast: powershell failed (%s): %s",
                             out.returncode, err[:200])
        except Exception as exc:  # never let a notifier break the agent
            logger.debug("windows-toast: toast failed: %s", exc)

    threading.Thread(target=run, name="windows-toast", daemon=True).start()


def register(ctx) -> None:
    global _host_language_reader

    def _read_host_language():
        # Public plugin API (PluginContext.policy / HostPolicy.host_setting): returns
        # HERMES_LANGUAGE when set, else display.language from the serving profile's config.
        policy = getattr(ctx, "policy", None)
        if policy is None:
            return None
        return policy.host_setting("display.language")

    _host_language_reader = _read_host_language

    def cfg(key, default):
        try:
            val = ctx.get_config(key, default=default)
        except Exception:
            return default
        return default if val is None else val

    def skipped(platform) -> bool:
        skip = cfg("skip_platforms", ["cron"]) or []
        return bool(platform) and platform in skip

    def on_pre_llm_call(session_id=None, platform=None, **_):
        if session_id and not skipped(platform):
            with _lock:
                _turn_start[session_id] = time.monotonic()
                _last_summary.pop(session_id, None)
        return None

    def on_post_llm_call(session_id=None, assistant_response=None, **_):
        if session_id and assistant_response:
            with _lock:
                _last_summary[session_id] = str(assistant_response)
        return None

    def on_subagent_start(child_session_id=None, **_):
        if child_session_id:
            with _lock:
                _subagent_sessions.add(child_session_id)
        return None

    def on_session_end(session_id=None, completed=False, interrupted=False, failed=False,
                       turn_exit_reason=None, platform=None, **_):
        if not session_id or skipped(platform):
            return
        with _lock:
            start = _turn_start.pop(session_id, None)
            summary = _last_summary.pop(session_id, "")
            if session_id in _subagent_sessions:
                _subagent_sessions.discard(session_id)
                return
            if start is None:  # no matching turn start (e.g. CLI exit-handler duplicate)
                return
            now = time.monotonic()
            if now - _last_done.get(session_id, 0) < 5:
                return
            elapsed = now - start
            if elapsed < int(cfg("completion_min_seconds", 30)):
                return
            _last_done[session_id] = now

        took = _took(elapsed)
        line_width = int(cfg("line_width", _LINE_WIDTH_DEFAULT))
        strings = _STRINGS[_resolve_language(cfg("language", "auto"))]
        if completed and not failed:
            lines = []
            if cfg("show_summary", True) and summary:
                lines = _summary_lines(summary, int(cfg("summary_chars", 80)), line_width)
            _send_toast(f"{strings['complete']} · {took}", lines)
        elif cfg("notify_failures", True) and not interrupted:
            msg = (strings["ended_reason"].format(reason=turn_exit_reason)
                   if turn_exit_reason else strings["ended"])
            lines = _wrap_lines(_strip_markdown(msg), line_width)
            _send_toast(f"{strings['stopped']} · {took}", lines)

    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("post_llm_call", on_post_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("subagent_start", on_subagent_start)
