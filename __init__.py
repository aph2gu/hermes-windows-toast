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
WinRT ToastNotificationManager. Windows only displays toasts for an AppUserModelID that has a
Start Menu shortcut, so the first toast creates "%APPDATA%\\Microsoft\\Windows\\Start Menu\\
Programs\\Hermes Toast.lnk" carrying AppUserModelID ``hermes.windows-toast``. Every PowerShell
call runs on a short-lived daemon thread, so hooks never block the agent. Nothing leaves the
machine: no network, no telemetry, only a local toast.
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import subprocess
import threading
import time

logger = logging.getLogger(__name__)

APP_ID = "hermes.windows-toast"
_TITLE_COMPLETE = "Hermes: task complete"
_TITLE_STOPPED = "Hermes: task stopped"
_PS_FALLBACKS = (
    "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe",
)

_lock = threading.Lock()
_turn_start: dict[str, float] = {}        # session_id -> monotonic start
_last_summary: dict[str, str] = {}        # session_id -> last assistant reply
_subagent_sessions: set[str] = set()      # child session ids (never notify)
_last_done: dict[str, float] = {}         # session_id -> last notify time (dedupe)

# One PowerShell script, compiled once per process and passed via -EncodedCommand. The title and
# body arrive as environment variables (never interpolated into code), and are XML-escaped in
# PowerShell. The Start Menu shortcut is created only when missing: it carries the AppUserModelID
# that lets Windows show the toast under the name "Hermes Toast".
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
$title = [System.Security.SecurityElement]::Escape([string]$env:HERMES_TOAST_TITLE)
$body = [System.Security.SecurityElement]::Escape([string]$env:HERMES_TOAST_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template=""ToastText02""><text id=""1"">$title</text><text id=""2"">$body</text></binding></visual></toast>")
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


def _took(elapsed: float) -> str:
    secs = int(elapsed)
    mins, secs = divmod(secs, 60)
    return f"{mins}m {secs:02d}s" if mins else f"{secs}s"


def _send_toast(title: str, body: str) -> None:
    """Show one toast on a daemon thread; never raises into the agent."""
    def run() -> None:
        exe = _powershell()
        if not exe:
            logger.debug("windows-toast: powershell.exe not found (not WSL/Windows); skipping toast")
            return
        try:
            env = dict(os.environ)
            env["HERMES_TOAST_TITLE"] = title
            env["HERMES_TOAST_BODY"] = body
            out = subprocess.run(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                 "-EncodedCommand", _ENCODED_SCRIPT],
                env=env, capture_output=True, text=True, timeout=25,
            )
            if out.returncode != 0:
                logger.debug("windows-toast: powershell failed (%s): %s",
                             out.returncode, (out.stderr or "").strip()[:200])
        except Exception as exc:  # never let a notifier break the agent
            logger.debug("windows-toast: toast failed: %s", exc)

    threading.Thread(target=run, name="windows-toast", daemon=True).start()


def register(ctx) -> None:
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
        if completed and not failed:
            body = f"Finished in {took}"
            if cfg("show_summary", True) and summary:
                body += f" — {_clip(summary, int(cfg('summary_chars', 80)))}"
            _send_toast(_TITLE_COMPLETE, body)
        elif cfg("notify_failures", True) and not interrupted:
            reason = f" ({turn_exit_reason})" if turn_exit_reason else ""
            _send_toast(_TITLE_STOPPED, f"Ended without finishing after {took}{reason}")

    ctx.register_hook("pre_llm_call", on_pre_llm_call)
    ctx.register_hook("post_llm_call", on_post_llm_call)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_hook("subagent_start", on_subagent_start)
