# herdr-portal-win: Windows + AI 停滞检测改造计划

上游：`loofare/herdr-portal` v1.3.0，MIT，2026-11-18 更新，7★。
本仓库：`Yyu-ang/herdr-portal`（fork），目标是在上游总控大屏基础上加两件事：
1. Windows 可用（用户主力机 Windows + herdr TUI 0.9.3）；
2. AI 判“停在半路”：不只看 idle/working/blocked，要读屏判断任务是否未完成。

## 上游已有的底子（不用重写）

- `board/collect.py`：`collect()` 聚合全部 workspace/tab/pane，状态 `blocked/working/idle/done/unknown`，
  已有 `background_running()`（主 agent 已 idle/done 但子代理还在跑）、`track_pane_activity()`（每秒采样
  pane 变化，记“静默多久”）、`cleanup_scan()`（按静默阈值筛可释放 pane）。
- `board/tui.py`：curses 看板，三列 waiting/running/ready，点卡片跳转、回车进会话。
- `board/server.py`：`127.0.0.1:8787` Web 大屏，token 鉴权，可在浏览器回消息。

## Windows 堵点（实查代码，待真机验证）

1. `herdr-plugin.toml`：`platforms = ["macos", "linux"]`，未声明 windows；
   两个 action 用 `bash scripts/open-board.sh` / `open-web.sh`，pane 用 `python3 board/tui.py`。
2. `board/tui.py:13`：`import curses`，Windows 标准库没有 curses，需 `windows-curses` 或
   Web 大屏先行、TUI 后补。
3. `board/daemon.py`：`import signal`，`stop` 靠 pid + 命令行比对，Windows 信号/进程模型不同。
4. `board/collect.py:1082` `_find_terminal_app()`、`1059` `_process_table()` 疑似 Unix `ps` 路线，
   需在 Windows 上实测 `herdr agent list / pane read` 是否已够用（大概率够用，collect 主路走 herdr CLI）。
5. 路径：`logutil.py` 默认 `~/.local/state/herdr-portal`，`collect.py:1178` 默认 `~/.cache/herdr-portal`，
   Windows 上应改走 `%LOCALAPPDATA%` / `Path.home()/.cache` 回退。
6. 会话文件路径（`~/.pi/agent/sessions`、`~/.claude/projects`、`~/.codex/sessions` 等）本身跨平台，
   是 AI 判读的现成输入。

## AI 判“停在半路”设计（规则先行，AI 只判可疑项）

新状态 `stuck`，不替换原有五态，只叠加一列/一标：

- 规则筛（零模型成本）：`blocked` 超阈值；`working` 但 pane 静默超阈值；`idle/done` 但尾部输出含
  提问/报错/未完成标记；主 agent idle/done 但 `background_running()` 显示子代理还在跑——后者不算 stuck，
  算“未收尾”，单独标。
- AI 判（只对筛出的可疑会话）：读 `pane read` 尾部 + `read_session_extra()` 的会话摘要，
  判三类：等你输入 / 出错卡住 / 任务未完但 agent 已停。输出一句话原因 + 建议动作（回消息/重跑/忽略），
  只读不自动发消息。
- 展示：TUI 加 `stuck` 列置顶（或在 waiting 列前），Web 大屏同款卡片置顶，项目按 workspace 分组。

## 施工顺序

1. 先跑通 Web 大屏（不依赖 curses）：改 `platforms`、补 `scripts/open-web.ps1`、修 runtime/cache 路径、daemon Windows 化。
2. 再做 `stuck` 规则层 + `collect()` 透出 `stuck` 字段和原因，TUI/Web 共用。
3. 再接 AI 判读（本地模型/用户指定的 agent，只读可疑会话尾部）。
4. 最后补 Windows curses（`windows-curses`）或接受“Windows 只用 Web 大屏”。

## 不做的事

- 不改 herdr 本体，不碰 agent 会话内容以外的文件；不自动向 agent 发消息、不自动关 pane。
- 不把上游的 macOS/Linux 路径改坏：平台分支用 `sys.platform == "win32"` 隔离。
