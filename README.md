# hermes-windows-toast

English | [简体中文](README.zh-CN.md)

Native **Windows toast notifications** for long Hermes Agent turns — for Hermes running inside **WSL** (no Windows-side Hermes installation needed).

When a turn that ran at least `completion_min_seconds` (default **30s**) finishes, Windows shows a toast:

- **Hermes: task complete · 2m 13s** — up to two lines of plain-text summary of the final reply (markdown markers such as `**`, backticks and `#` are stripped); wording follows Hermes' display language (English and Simplified Chinese built in)
- **Hermes: task stopped · 1m 20s** — for long turns that ended without finishing (user interrupts are skipped)

## Install

From the Hermes plugin catalog:

```bash
hermes plugins install windows-toast
hermes plugins enable windows-toast
```

Or straight from GitHub:

```bash
hermes plugins install aph2gu/hermes-windows-toast
```

No dependencies, no API keys, no admin rights.

## Requirements

- Hermes running in **WSL** on **Windows 10/11** with WSL interop enabled (the default — `powershell.exe` must be reachable from the distro, which it is on a stock setup).
- On any other platform (plain Linux, macOS, Windows-side Hermes without `powershell.exe`) the plugin loads and does nothing.

## Settings

| Key | Type | Default | Description |
|---|---|---|---|
| `completion_min_seconds` | int | `30` | Only notify for turns that ran at least this long (`0` = every turn) |
| `notify_failures` | bool | `true` | Also notify when a long turn ends without finishing (never for user interrupts) |
| `show_summary` | bool | `true` | Include a short plain-text summary of the final reply in the toast body |
| `summary_chars` | int | `80` | Maximum characters of the reply summary before it is wrapped into two lines |
| `line_width` | int | `40` | Maximum display columns per toast body line (CJK character = 2 columns); the summary wraps into at most two lines |
| `language` | str | `auto` | Toast wording language: `auto` follows Hermes' `display.language`, or set `en` / `zh` (Simplified Chinese) explicitly |
| `skip_platforms` | list | `[cron]` | Session platforms that never notify |

Set them under `plugins.entries.windows-toast.settings` in `config.yaml`, or in the Desktop app's Settings → Plugins form.

## How it works

- Hooks: `pre_llm_call` records the turn start, `post_llm_call` keeps the final reply, `subagent_start` marks child sessions (never notified), `on_session_end` computes the duration and sends the toast.
- The toast is shown by Windows PowerShell (`powershell.exe`, reached over WSL interop) through the WinRT `ToastNotificationManager` (adaptive `ToastGeneric` template: a heading plus up to two text lines), on a short-lived daemon thread so hooks never block the agent. The title and body lines are sent to PowerShell **on stdin** as a UTF-8 JSON object `{"title", "lines": [...]}` (WSL does not forward Hermes environment variables to Windows processes unless they are named in `WSLENV`, so passing the text through the environment would show a blank toast), and the child gets an empty environment — nothing from Hermes, provider keys included, reaches it.
- The final reply is markdown, but toast text is plain, so the summary is flattened before display (code fences, headings, bold/italic/strike marks, inline code, links, quotes, list markers, HTML tags and table pipes are removed) and then wrapped by display width into up to two lines, ellipsized when the reply does not fit.
- Toast wording (titles, failure text) follows Hermes' active language (`HERMES_LANGUAGE` over `display.language`; the process locale is only used when the plugin runs outside Hermes) and can be overridden with the `language` setting. English and Simplified Chinese are built in; other languages fall back to English. The reply summary itself is always the model's own words.
- Windows 10/11 only shows toasts for an AppUserModelID that has a Start Menu shortcut. On the first toast the plugin creates `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Hermes Toast.lnk` (a shortcut to `powershell.exe`, doing nothing when launched) and stamps `System.AppUserModel.ID = hermes.windows-toast` on it. No admin rights are needed; the shortcut is what makes the toast appear as **Hermes Toast**.

## Derived from linux-notify

This plugin is **derived from [`linux-notify`](https://github.com/codepilots/hermes-linux-notify)** by Autumn Thomson (MIT, Copyright (c) 2026 Autumn Thomson): its hook structure (`pre_llm_call`/`on_session_end`/`subagent_start` timing and gating), `_clip`, config/skip helpers, duration wording and 5s dedupe are adapted from that plugin, with the transport swapped from Linux `notify-send`/D-Bus to Windows toasts (`powershell.exe` + WinRT `ToastNotificationManager`) for Hermes running inside WSL. The original copyright notice is retained in [LICENSE](LICENSE).

## Disclosure

- **Spawns a process**: `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand <script>` once per notification. The title and reply summary are passed on **stdin** as UTF-8 JSON; the child process gets an empty environment, so no Hermes variables (provider keys included) reach it — Windows provides PowerShell's own variables (`APPDATA`, `SystemRoot`, ...) as usual.
- **Writes one file**: the Start Menu shortcut `Hermes Toast.lnk`, only when it does not already exist.
- **No network calls, no telemetry, no credentials, no other files read.**
- The toast title and body (the short reply summary) are shown on screen and kept in your Windows notification history, just like any other Windows notification.

## Known issues

- Notifications are hidden when **Focus assist / Do Not Disturb** is on, or when notifications for **Hermes Toast** are switched off in Windows Settings → System → Notifications.
- The toast is attributed to **Hermes Toast** (the shortcut name). If you delete that shortcut it is recreated on the next notification.
- Delivery is best-effort: if `powershell.exe` is missing or fails, the plugin logs at debug level and the agent continues unaffected.

## Test

```bash
python -m pytest tests
```

The tests cover the timing/gating logic (threshold, summary clipping, subagent and platform skips, failures vs interrupts), markdown stripping and two-line wrapping with the toast sender stubbed out, and that the toast text goes over stdin with no environment passed to PowerShell.
