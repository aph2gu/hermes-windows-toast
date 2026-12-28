# hermes-windows-toast

[English](README.md) | 简体中文

为长耗时的 Hermes Agent 回合提供原生 **Windows 通知（Toast）** —— 适用于运行在 **WSL** 里的 Hermes（无需在 Windows 侧安装 Hermes）。

当一次耗时不少于 `completion_min_seconds`（默认 **30 秒**）的回合结束时，Windows 会弹出一条通知：

- **Hermes: task complete · 2m 13s**（中文界面显示为 **Hermes: 任务完成 · 2m 13s**）—— 最终回复的纯文本摘要，最多两行（`**`、反引号、`#` 等 Markdown 标记会被去掉）；文案语言跟随 Hermes 的显示语言（内置英文与简体中文）
- **Hermes: task stopped · 1m 20s**（中文界面显示为 **Hermes: 任务中止 · 1m 20s**）—— 长时间回合没有正常结束时提示（用户主动打断的不提示）

## 安装

从 Hermes 插件目录安装：

```bash
hermes plugins install windows-toast
hermes plugins enable windows-toast
```

或者直接从 GitHub 安装：

```bash
hermes plugins install aph2gu/hermes-windows-toast
```

无依赖、无需 API Key、无需管理员权限。

## 环境要求

- 在 **Windows 10/11** 的 **WSL** 里运行 Hermes，且已启用 WSL interop（默认开启 —— 标准安装下发行版里可以直接调用 `powershell.exe`）。
- 在其他平台（普通 Linux、macOS、没有 `powershell.exe` 的 Windows 侧 Hermes）上，插件会正常加载但什么也不做。

## 设置

| 键 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `completion_min_seconds` | int | `30` | 仅对耗时不少于该值的回合发通知（`0` = 每个回合都通知） |
| `notify_failures` | bool | `true` | 长时间回合没有完成时也通知（用户主动打断的除外） |
| `show_summary` | bool | `true` | 在通知正文中显示最终回复的纯文本摘要 |
| `summary_chars` | int | `80` | 摘要换行成两行前的最大字符数 |
| `line_width` | int | `40` | 通知正文每行的最大显示列数（中日韩字符按 2 列计）；摘要最多换成两行 |
| `language` | str | `auto` | 通知文案语言：`auto` 跟随 Hermes 的 `display.language`，也可显式设为 `en` / `zh`（简体中文） |
| `skip_platforms` | list | `[cron]` | 永不发通知的会话平台 |

在 `config.yaml` 的 `plugins.entries.windows-toast.settings` 下设置，或在桌面端「设置 → 插件」表单中修改。

## 工作原理

- 钩子：`pre_llm_call` 记录回合开始时间，`post_llm_call` 保存最终回复，`subagent_start` 标记子会话（永不通知），`on_session_end` 计算耗时并发出通知。
- 通知由 Windows PowerShell（`powershell.exe`，经由 WSL interop）通过 WinRT `ToastNotificationManager` 显示（自适应 `ToastGeneric` 模板：一个标题加最多两行正文），运行在短生命周期的 daemon 线程上，所以钩子不会阻塞 agent。标题和正文行以 UTF-8 JSON `{"title", "lines": [...]}` 经 **stdin** 传给 PowerShell（WSL 不会把 Hermes 的环境变量转发给 Windows 进程，除非写进 `WSLENV`，所以用环境变量传文本会显示成空白通知），子进程拿到的是空环境 —— Hermes 的任何东西（包括模型密钥）都不会传进去。
- 最终回复是 Markdown，而通知文本是纯文本，所以显示前会把摘要压平（去掉代码围栏、标题、加粗/斜体/删除线标记、行内代码、链接、引用、列表符号、HTML 标签和表格竖线），再按显示宽度换成最多两行，放不下时以省略号结尾。
- 通知文案（标题、失败提示）跟随 Hermes 当前语言（`HERMES_LANGUAGE` 优先于 `display.language`；只有在 Hermes 之外运行插件时才看进程 locale），也可用 `language` 设置覆盖。目前内置英文和简体中文，其他语言回落到英文。回复摘要本身永远是模型写的原文。
- Windows 10/11 只显示已注册 AppUserModelID 的通知。第一次发通知时插件会创建 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Hermes Toast.lnk`（指向 `powershell.exe`、打开即退出的快捷方式），并给它写入 `System.AppUserModel.ID = hermes.windows-toast`。无需管理员权限；正是这个快捷方式让通知显示为 **Hermes Toast**。

## 派生自 linux-notify

本插件**派生自 Autumn Thomson 的 [`linux-notify`](https://github.com/codepilots/hermes-linux-notify)**（MIT，Copyright (c) 2026 Autumn Thomson）：钩子结构（`pre_llm_call` / `on_session_end` / `subagent_start` 的计时与门控）、`_clip`、配置/跳过辅助函数、耗时措辞以及 5 秒去重都改编自该插件；传输方式从 Linux 的 `notify-send` / D-Bus 换成了 Windows 通知（`powershell.exe` + WinRT `ToastNotificationManager`），以便在 WSL 中运行。原始版权声明保留在 [LICENSE](LICENSE) 中。

## 披露

- **启动进程**：每条通知运行一次 `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand <script>`。标题与回复摘要经 **stdin** 以 UTF-8 JSON 传入；子进程环境为空，因此没有任何 Hermes 变量（包括模型密钥）会传给它 —— Windows 照常提供 PowerShell 自己的变量（`APPDATA`、`SystemRoot` 等）。
- **写一个文件**：开始菜单快捷方式 `Hermes Toast.lnk`，仅在不存在时创建。
- **无网络请求、无遥测、无凭据、不读取其他文件。**
- 通知标题与正文（回复的简短摘要）会显示在屏幕上并保留在 Windows 通知历史中，和其他 Windows 通知一样。

## 已知问题

- 开启 **专注助手 / 请勿打扰**，或在 Windows 设置 → 系统 → 通知 中关闭 **Hermes Toast** 的通知后，通知会被隐藏。
- 通知归属显示为 **Hermes Toast**（快捷方式名称）。如果删掉这个快捷方式，下次通知时会重新创建。
- 投递是尽力而为：如果 `powershell.exe` 缺失或执行失败，插件只在 debug 级别记录日志，agent 不受影响。
- 目前只内置英文与简体中文文案；`zh-hant`（繁體中文）等其他语言暂时显示英文文案（回复摘要本身仍是模型输出的原文）。

## 测试

```bash
python -m pytest tests
```

测试覆盖：计时/门控逻辑（阈值、摘要截断、子会话与平台跳过、失败与打断）、Markdown 清洗与两行换行、文案语言检测与中英文案（以上均在 stub 掉通知发送器的前提下），以及通知文本经 stdin 传递且子进程不带环境变量。
